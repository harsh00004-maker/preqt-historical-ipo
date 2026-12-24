"""Step 1: Clean raw anchor investor names and group them into Parent Entities.

Reads `ipo_anchor_investors` from `data/anchor_records.sqlite`, cleans OCR/PDF
artifacts, extracts `parent_entity` and `investor_type`, clusters near-duplicate
scheme names, and writes a reviewable preview CSV (`data/anchor_step1_preview.csv`).
"""
from __future__ import annotations

import csv
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from .orm import AnchorBase, AnchorInvestorAliasRow, AnchorInvestorRow, IpoAnchorInvestorRow

DEFAULT_DB_PATH = Path("data/anchor_records.sqlite")
DEFAULT_OUT_CSV = Path("data/anchor_step1_preview.csv")

# Ordered from most specific to more general so multi-word brands match first.
PARENT_RULES: list[tuple[str, str, str]] = [
    (r"\bADITYA\s*BIRLA\b|\bBIRLA\s*SUN\s*LIFE\b|\bABSL\b", "Aditya Birla Sun Life", "Mutual Fund / Insurance"),
    (r"\bICICI\s*PRU(?:DENTIAL)?\b|\bICICI\b", "ICICI Group", "Mutual Fund / Insurance"),
    (r"\bHDFC\b", "HDFC Group", "Mutual Fund / Insurance"),
    (r"\bSBI\b|\bSTATE\s*BANK\s*OF\s*INDIA\b", "SBI", "Mutual Fund / Insurance"),
    (r"\bNIPPON\b", "Nippon India", "Mutual Fund"),
    (r"\bKOTAK\b", "Kotak Mahindra", "Mutual Fund / Bank"),
    (r"\bAXIS\b", "Axis Group", "Mutual Fund"),
    (r"\bMOTILAL\s*OSWAL\b", "Motilal Oswal", "Mutual Fund / AIF"),
    (r"\bEDELWEISS\b", "Edelweiss", "Mutual Fund / AIF"),
    (r"\bBANDHAN\b", "Bandhan", "Mutual Fund"),
    (r"\bTATA\b", "Tata", "Mutual Fund / Insurance"),
    (r"\bMIRAE\s*ASSET\b", "Mirae Asset", "Mutual Fund"),
    (r"\bDSP\b", "DSP", "Mutual Fund"),
    (r"\bQUANT\b", "Quant", "Mutual Fund"),
    (r"\bMAHINDRA\s*MANULIFE\b", "Mahindra Manulife", "Mutual Fund"),
    (r"\bCANARA\s*ROBECO\b", "Canara Robeco", "Mutual Fund"),
    (r"\bBARODA\s*BNP\b|\bBNP\s*PARIBAS\b", "Baroda BNP Paribas", "Mutual Fund / FPI"),
    (r"\bBAJAJ\s*FINSERV\b|\bBAJAJ\s*ALLIANZ\b", "Bajaj Finserv / Allianz", "Mutual Fund / Insurance"),
    (r"\bFRANKLIN\b|\bTEMPLETON\b", "Franklin Templeton", "Mutual Fund / FPI"),
    (r"\bINVESCO\b", "Invesco", "Mutual Fund / FPI"),
    (r"\bHSBC\b", "HSBC", "Mutual Fund / FPI"),
    (r"\bPGIM\b", "PGIM India", "Mutual Fund"),
    (r"\bSUNDARAM\b", "Sundaram", "Mutual Fund"),
    (r"\bUTI\b", "UTI", "Mutual Fund"),
    (r"\bJM\s*FINANCIAL\b", "JM Financial", "Mutual Fund / AIF"),
    (r"\bUNION\s*(?:MUTUAL|MF|FLEXI|LARGE|MID|SMALL|MULTI|HYBRID|BALANCED|VALUE|EQUITY|ELSS|FOCUSED|INNOVATION|BUSINESS)\b", "Union", "Mutual Fund"),
    (r"\bBANK\s*OF\s*INDIA\b", "Bank of India", "Mutual Fund"),
    (r"\b360\s*ONE\b", "360 ONE", "Mutual Fund / AIF"),
    (r"\b3P\s*INDIA\b", "3P India", "AIF"),
    (r"\bABAKKUS\b", "Abakkus", "AIF"),
    (r"\bAVENDUS\b", "Avendus", "AIF"),
    (r"\bNUVAMA\b", "Nuvama", "AIF"),
    (r"\bWHITEOAK\b|\bASHOKA\b", "WhiteOak / Ashoka", "FPI / AIF"),
    (r"\bGOLDMAN\s*SACHS\b", "Goldman Sachs", "FPI"),
    (r"\bMORGAN\s*STANLEY\b", "Morgan Stanley", "FPI"),
    (r"\bJ\.?P\.?\s*MORGAN\b|\bJPMORGAN\b", "JPMorgan", "FPI"),
    (r"\bSOCIETE\s*GENERALE\b", "Societe Generale", "FPI"),
    (r"\bNOMURA\b", "Nomura", "FPI"),
    (r"\bCITIGROUP\b", "Citigroup", "FPI"),
    (r"\bBOFA\b|\bBANK\s*OF\s*AMERICA\b", "BofA Securities", "FPI"),
    (r"\bALLIANZ\b", "Allianz Global", "FPI"),
    (r"\bAMUNDI\b", "Amundi", "FPI"),
    (r"\bABU\s*DHABI\s*INVESTMENT\b|\bADIA\b", "Abu Dhabi Investment Authority", "Sovereign Fund"),
    (r"\bLIFE\s*INSURANCE\s*CORPORATION\b|\bLIC\s*MF\b|\bLIC\b", "LIC", "Insurance"),
    (r"\bRAJASTHAN\s*GLOBAL\b", "Rajasthan Global", "Domestic Institutional / NBFC"),
    (r"\bVIKASA\b", "Vikasa Capital", "FPI"),
    (r"\bSAINT\s*CAPITAL\b", "Saint Capital", "FPI"),
    (r"\bNEGEN\b", "Negen Capital", "AIF"),
    (r"\bAARTH\b", "Aarth", "AIF"),
    (r"\bIKIGAI\b", "Ikigai", "AIF"),
    (r"\bAMANSA\b", "Amansa", "FPI"),
    (r"\bSTEADVIEW\b", "Steadview Capital", "FPI"),
    (r"\bMALABAR\b", "Malabar", "FPI / AIF"),
    (r"\bMAX\s*LIFE\b", "Max Life Insurance", "Insurance"),
    (r"\bAGEAS\s*FEDERAL\b", "Ageas Federal Life", "Insurance"),
    (r"\bTATA\s*AIA\b", "Tata AIA Life", "Insurance"),
    (r"\bFIDELITY\b", "Fidelity", "FPI"),
    (r"\bBLACKROCK\b", "BlackRock", "FPI"),
    (r"\bVANGUARD\b", "Vanguard", "FPI"),
    (r"\bWELLINGTON\b", "Wellington Management", "FPI"),
    (r"\bT\.?\s*ROWE\s*PRICE\b", "T. Rowe Price", "FPI"),
    (r"\bGOVERNMENT\s*OF\s*SINGAPORE\b|\bMONETARY\s*AUTHORITY\s*OF\s*SINGAPORE\b", "Singapore Sovereign (GIC / MAS)", "Sovereign Fund"),
    (r"\bPINE\s*BRIDGE\b|\bPINEBRIDGE\b", "PineBridge", "FPI"),
    (r"\bEAST\s*SPRING\b|\bEASTSPRING\b", "Eastspring Investments", "FPI"),
    (r"\bJUPITER\b", "Jupiter", "FPI"),
    (r"\bCOPTHALL\b", "Copthall Mauritius", "FPI"),
    (r"\bOPTIMIX\b", "Optimix", "FPI"),
    (r"\bNATIXIS\b", "Natixis", "FPI"),
    (r"\bCARMIGNAC\b", "Carmignac", "FPI"),
    (r"\bNEUBERGER\b", "Neuberger Berman", "FPI"),
    (r"\bCLSA\b", "CLSA Global", "FPI"),
    (r"\bAL\s*MEHWAR\b", "Al Mehwar", "Sovereign Fund"),
    (r"\bQUANTUM\b", "Quantum", "Mutual Fund"),
    (r"\bNAV\s*CAPITAL\b", "NAV Capital", "FPI"),
    (r"\bFINAVENUE\b", "Finavenue", "AIF"),
    (r"\bCRAFT\s*EMERGING\b", "Craft Emerging Market Fund", "FPI"),
    (r"\bMERU\s*INVESTMENT\b", "Meru Investment", "FPI"),
    (r"\bASTORNE\b", "Astorne Capital", "FPI"),
    (r"\bNEXT\s*ORBIT\b", "Next Orbit", "AIF"),
    (r"\bASHIKA\b", "Ashika Global", "Domestic Institutional / NBFC"),
    (r"\bSHINESTAR\b", "Shine Star", "Domestic Institutional / NBFC"),
    (r"\bSTEPTRADE\b", "Steptrade", "AIF"),
    (r"\bMONEYWISE\b", "Moneywise", "Domestic Institutional / NBFC"),
    (r"\bLRSD\s*SECURITIES\b", "LRSD Securities", "Domestic Institutional / NBFC"),
    (r"\bM7\s*GLOBAL\b", "M7 Global", "FPI"),
    (r"\bZETA\s*GLOBAL\b", "Zeta Global", "FPI"),
    (r"\bSB\s*OPPORTUNITIES\b", "SB Opportunities Fund", "AIF"),
    (r"\bCHANAKYA\b", "Chanakya", "AIF"),
    (r"\bINVICTA\b", "Invicta", "AIF"),
    (r"\bMINERVA\b", "Minerva", "FPI"),
    (r"\bABUNDANTIA\b", "Abundantia Capital", "FPI"),
    (r"\bPERSISTENT\s*GROWTH\b", "Persistent Growth Fund", "AIF"),
    (r"\bKINGSMAN\b", "Kingsman Wealth", "FPI"),
    (r"\bRESONANCE\b", "Resonance Opportunities", "AIF"),
    (r"\bBEACON\s*STONE\b", "Beacon Stone", "FPI"),
    (r"\bVOLRADO\b", "Volrado Venture", "AIF"),
    (r"\bTROO\s*CAPITAL\b", "Troo Capital", "FPI"),
    (r"\bAUTHUM\b", "Authum Investment", "Domestic Institutional / NBFC"),
    (r"\bBAILLIE\b", "Baillie Gifford", "FPI"),
    (r"\bSAMCO\b", "Samco", "Mutual Fund"),
    (r"\bCARNELIAN\b|\bCARNEL\b", "Carnelian", "AIF"),
    (r"\bSUBHKAM\b", "Subhkam Ventures", "Domestic Institutional / NBFC"),
    (r"\bLC\s*PHAROS\b|\bLCPHA\b", "LC Pharos", "FPI"),
    (r"\bSHAMYAK\b", "Shamyak Investment", "Domestic Institutional / NBFC"),
    (r"\bVIJIT\s*GROWTH\b", "Vijit Growth Fund", "AIF"),
    (r"\bHELIOS\b", "Helios", "Mutual Fund"),
    (r"\bITI\s+(?:LARGE|MID|MULTI|FLEXI|SMALL|VALUE|BALANCED|FOCUSED|BANKING|PHARMA)\b", "ITI Mutual Fund", "Mutual Fund"),
    (r"\bTAURUS\b", "Taurus", "Mutual Fund"),
    (r"\bGROWW\b", "Groww", "Mutual Fund"),
    (r"\bHOLANI\b", "Holani Venture Capital", "AIF"),
    (r"\bBENGAL\s+FINANCE\b", "Bengal Finance and Investment", "Domestic Institutional / NBFC"),
    (r"\bCHHATISGARH\b", "Chhattisgarh Investments", "Domestic Institutional / NBFC"),
    (r"\bABERDEEN\b", "Aberdeen", "FPI"),
    (r"\bMANULIFE\b", "Manulife", "FPI"),
    (r"\bFIAM\s+GROUP\b", "FIAM Group", "FPI"),
    (r"\bBORDER\s+TO\s*COAST\b", "Border to Coast", "FPI"),
    (r"\bGOVERNMENT\s+PENSION\s+FUND\b", "Government Pension Fund Global (Norway)", "Sovereign Fund"),
    (r"\bSANSHI\s+FUND\b", "Sanshi Fund", "AIF"),
    (r"\bEKAMYA\b", "Ekamya Pragati", "AIF"),
    (r"\bWINRO\s+COMMERCIAL\b", "Winro Commercial", "Domestic Institutional / NBFC"),
    (r"\bINDIA\s+MAX\s+INVESTMENT\b", "India Max Investment", "FPI"),
    (r"\bAMUNDSEN\s+DIVERSIFIED\b", "Amundsen Diversified Master", "FPI"),
    (r"\bAMERICAN\s+FUNDS\b", "American Funds", "FPI"),
    (r"\bSMALL\s*CAP\s*WORLD\s*FUND\b", "Smallcap World Fund", "FPI"),
    (r"\bTOCU\s+EUROPE\b", "TOCU Europe", "FPI"),
    (r"\bSCHRODER\b", "Schroder", "FPI"),
    (r"\bSWYOM\b", "Swyom India Alpha Fund", "AIF"),
    (r"\bVINEY\s+GROWTH\b", "Viney Growth Fund", "AIF"),
    (r"\bGROBIZ\b", "Grobiz SME Opportunity Fund", "AIF"),
    (r"\bTATTVAM\b", "Tattvam AIF", "AIF"),
    (r"\bARNEST\b", "Arnesta Global", "FPI"),
    (r"\bZEAL\s+GLOBAL\b", "Zeal Global Opportunities", "FPI"),
    (r"\bYR\s+INVESTMENT\b", "YR Investment Opportunities Fund", "AIF"),
    (r"\bGHISALLO\b", "Ghisallo Master Fund", "FPI"),
    (r"\bINTI\s+CAPITAL\b", "Inti Capital VCC", "FPI"),
    (r"\bMILI\s+CAPITAL\b", "Mili Capital", "FPI"),
    (r"\bNARNOLIA\b", "Narnolia", "AIF"),
]

# Common OCR typos / spaced-out brand tokens seen in BSE/NSE anchor PDFs
_OCR_REPLACEMENTS: list[tuple[str, str]] = [
    (r"\bJLIFE\b", "LIFE"),
    (r"\bS\s+OCIETE\b", "SOCIETE"),
    (r"\bRAJAS\s+THAN\b", "RAJASTHAN"),
    (r"\bNAV\s+CAP\s*IT\s*A\s*L\b", "NAV CAPITAL"),
    (r"\bFIN\s+A\s+VENUE\b", "FINAVENUE"),
    (r"\bOPT\s+I\s+MIX\s+WHOLES\s+ALE\b", "OPTIMIX WHOLESALE"),
    (r"\bCHAN\s+A\s+KYA\b", "CHANAKYA"),
    (r"\bCAR\s+MIG\s+NAC\b", "CARMIGNAC"),
    (r"\bNAT\s+I\s+XIS\b", "NATIXIS"),
    (r"\bNEU\s+BERGER\s+BERM\s+AN\b", "NEUBERGER BERMAN"),
    (r"\bIN\s+V\s+I\s+CTA\b", "INVICTA"),
    (r"\bMINER\s+V\s+A\b", "MINERVA"),
    (r"\bV\s+OLR\s+ADO\b", "VOLRADO"),
    (r"\bLRSD\s*SE\s*CUR\s+I\s+TIES\b", "LRSD SECURITIES"),
    (r"\bKINGS\s+MAN\b", "KINGSMAN"),
    (r"\bM\s+7\s+GLOBAL\b", "M7 GLOBAL"),
    (r"\bASTORNE\s+CAP\s+IT\s+A\s+L\b", "ASTORNE CAPITAL"),
    (r"\bSTEP\s+TRADE\b", "STEPTRADE"),
    (r"\bSHINE\s+STAR\b", "SHINESTAR"),
    (r"\bMONEY\s+WISE\b", "MONEYWISE"),
    (r"\bABUNDANT\s+I\s+A\s+CAP\s*IT\s*A\s*L\b", "ABUNDANTIA CAPITAL"),
    (r"\bBAIL\s+LIE\b", "BAILLIE"),
    (r"\bBLACK\s+ROCK\b", "BLACKROCK"),
    (r"\bSAM\s+CO\b", "SAMCO"),
    (r"\bCAR\s+NEL\b", "CARNEL"),
    (r"\bLCPH\s+A\b", "LCPHA"),
    (r"\bSHAM\s+YAK\b", "SHAMYAK"),
    (r"\bSCHROD\s+ERIN\b", "SCHRODER"),
    (r"\bA\s+B\s+A\s*KKUS\b", "ABAKKUS"),
    (r"\bA\s+MANS\s+A\b", "AMANSA"),
    (r"\bALL\s+I\s+AN\s*Z\b", "ALLIANZ"),
    (r"\bASH\s+I\s*K\s*A\b", "ASHIKA"),
    (r"\bASH\s+OK\s+A\b", "ASHOKA"),
    (r"\bA\s+V\s+ENDUS\b", "AVENDUS"),
    (r"\bA\s+URIG\s+IN\b", "AURIGIN"),
    (r"\bA\s+RY\s+A\s*B\s*HAT\s+A\b", "ARYABHATA"),
    (r"\bI\s+K\s+I\s+G\s+A\s+I\b", "IKIGAI"),
    (r"\b3\s+6\s+0\s+ONE\b", "360 ONE"),
    (r"\bV\s+CC\b", "VCC"),
    (r"\bSOCIETEGENERALE\b", "SOCIETE GENERALE"),
    (r"\bPRIVATELIMITED\b", "PRIVATE LIMITED"),
    (r"\bADITYABIRLASUNLIFEMNCFUND\b", "ADITYA BIRLA SUN LIFE MNC FUND"),
    (r"\bFIN\s+SER\s+V\b", "FINSERV"),
    (r"\bSING\s+PORE\b", "SINGAPORE"),
    (r"\bCHAN\s+A\s+K[AY]*\s+A\b", "CHANAKYA"),
    (r"\bABUD\s*HAB\s*I\b|\bA\s+BUD\s+HAB\s+I\b", "ABU DHABI"),
    (r"\bA\s+SHIK\s+A\b", "ASHIKA"),
    (r"\bA\s+STORNE\b", "ASTORNE"),
    (r"\bCAP\s*IT\s*A\s*L\b", "CAPITAL"),
    (r"\bOPPOR\s*TUN\s*IT\s*(?:IES|TES)\b", "OPPORTUNITIES"),
    (r"\bCO\s*MMERC(?:IAL|LAL)\b", "COMMERCIAL"),
    (r"\bGHIS\s+A\s+LLO\b", "GHISALLO"),
    (r"\bFUN\s+DLP\b", "FUND LP"),
    (r"\bFIN\s+AN\s+CE\b", "FINANCE"),
    (r"\bSANSH\s+I\b", "SANSHI"),
    (r"\bEKAMY\s*APR\s*A\s*GAT\s*I\b", "EKAMYA PRAGATI"),
    (r"\bSWYO\s*MIND\s*I\s*A\b", "SWYOM INDIA"),
    (r"\bV\s*I\s*NEY\b", "VINEY"),
    (r"\bGROB\s*I\s*Z\b", "GROBIZ"),
    (r"\bTAT\s+TVAM\b", "TATTVAM"),
    (r"\bA\s*RNEST\s*A\b", "ARNESTA"),
    (r"\bINT\s+I\s+CAP\b", "INTI CAP"),
    (r"\bMIL\s+I\s+CAP\b", "MILI CAP"),
    (r"\bNARNOL\s+I\s+A\b", "NARNOLIA"),
    (r"\bHOL\s+AN\s+I\b", "HOLANI"),
    (r"\bPMORG\s*AN\s+FUNDS\b", "JPMORGAN FUNDS"),
    (r"^C\s+ITI\b", "ITI"),
    (r"\bADITYABIRLASUNLIFE", "ADITYA BIRLA SUN LIFE "),
    (r"\bNIPPONLIFEINDIA", "NIPPON LIFE INDIA "),
    (r"\bAXISMUTUALFUND", "AXIS MUTUAL FUND "),
    (r"\bICICIPRUDENTIAL", "ICICI PRUDENTIAL "),
    (r"\bKOTAKMAHINDRA", "KOTAK MAHINDRA "),
    (r"\bKOTAK(?=[A-Z]{4,})", "KOTAK "),
    (r"\bTATAMUTUALFUND", "TATA MUTUAL FUND "),
    (r"\bSBIMUTUALFUND", "SBI MUTUAL FUND "),
    (r"\bHDFCMUTUALFUND", "HDFC MUTUAL FUND "),
    (r"\bFIDELITYSECURITIESFUND", "FIDELITY SECURITIES FUND "),
]


def _collapse_spaced_letters(text: str) -> str:
    """Collapse runs of 3+ single uppercase letters separated by spaces (e.g. 'I K I G A I')."""
    return re.sub(
        r"\b(?:[A-Z]\s+){2,}[A-Z]\b",
        lambda m: m.group(0).replace(" ", ""),
        text,
    )


def clean_investor_name(raw: str) -> str:
    """Normalize PDF/OCR noise while keeping scheme-level identity intact."""
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", (raw or "")).strip().upper()
    # Normalize unicode dashes/quotes to ASCII
    s = s.replace("\u2010", "-").replace("\u2013", "-").replace("\u2014", "-")
    s = s.replace("\u2018", "'").replace("\u2019", "'")

    # Strip leaked leading list markers like "(A) ", "1. ", "11 ", "6 "
    s = re.sub(r"^\([A-Z0-9]+\)\s*", "", s)
    s = re.sub(r"^\d{1,2}\.\s*", "", s)
    if not re.match(r"^(?:360|3P|3\s+6\s+0)\b", s):
        s = re.sub(r"^\d{1,2}\s+(?=[A-Z])", "", s)
    s = re.sub(r"\s+152/\s*$", "", s)

    for pattern, repl in _OCR_REPLACEMENTS:
        s = re.sub(pattern, repl, s)
    s = _collapse_spaced_letters(s)

    # Fix A/C variants like "A C -", "A/C-", "A/CADITYA"
    s = re.sub(r"\bA\s*/\s*C\b", "A/C", s)
    s = re.sub(r"\bA\s+C\s*-", "A/C -", s)
    s = re.sub(r"A/C([A-Z])", r"A/C \1", s)
    s = re.sub(r"([A-Z])A/C\b", r"\1 A/C", s)

    # Standardize corporate suffixes & whitespace
    s = re.sub(r"\s*-\s*", " - ", s)
    s = re.sub(r"\s+", " ", s).strip(" -.,")
    return s


def extract_scheme_name(cleaned: str) -> str:
    """Strip trustee/umbrella prefix when 'A/C' separates trustee from scheme."""
    # e.g. "NIPPON LIFE INDIA TRUSTEE LTD - A/C NIPPON INDIA SMALL CAP FUND" -> scheme part
    if "A/C" in cleaned:
        parts = [p.strip(" -") for p in cleaned.split("A/C") if p.strip(" -")]
        if parts:
            # Take the last non-empty segment if it's substantive
            candidate = parts[-1]
            if len(candidate) >= 6:
                return candidate
    return cleaned


_CORPORATE_SUFFIX_RE = re.compile(
    r"\b(?:TRUSTEES?|PRIVATE|LIMITED|LTD|PVT|COMPANY|CO|ASSET\s+MANAGEMENT|AMC|MUTUAL\s+FUND|MF|INDIA\s+TRUSTEE)\b",
    re.IGNORECASE,
)
_GENERIC_PARENTS = frozenset({"", "THE", "INDIA", "FUND", "FUNDS", "TRUST", "AIF", "VCC", "ICAV", "PLC"})


def _auto_extract_parent(cleaned: str) -> Optional[str]:
    """Automatically infer a parent/AMC group from Trustee, A/C, or Umbrella prefixes."""
    candidate = ""
    if "A/C" in cleaned:
        left = cleaned.split("A/C", 1)[0].strip(" -.,")
        if len(left) >= 4:
            candidate = left
    elif " - " in cleaned:
        left = cleaned.split(" - ", 1)[0].strip(" -.,")
        if len(left) >= 5:
            candidate = left
    elif "MUTUAL FUND" in cleaned:
        left = cleaned.split("MUTUAL FUND", 1)[0].strip(" -.,")
        if len(left) >= 3:
            candidate = left

    if not candidate:
        return None

    # Strip corporate/trustee boilerplate to get the clean group/brand name
    stripped = _CORPORATE_SUFFIX_RE.sub("", candidate)
    stripped = re.sub(r"\s+", " ", stripped).strip(" -.,/")
    if len(stripped) < 4 or stripped in _GENERIC_PARENTS:
        return None
    return stripped.title()


def infer_parent_and_type(cleaned: str) -> tuple[str, str]:
    """Map a cleaned investor name to (parent_entity, investor_type)."""
    for pattern, parent, inv_type in PARENT_RULES:
        if re.search(pattern, cleaned):
            # Refine generic "Mutual Fund / Insurance" based on actual string
            if "/" in inv_type:
                if "INSURANCE" in cleaned or "LIFE" in cleaned and "TRUSTEE" not in cleaned and "MUTUAL" not in cleaned and "FUND" not in cleaned:
                    inv_type = "Insurance"
                elif "MUTUAL" in cleaned or "FUND" in cleaned or "TRUSTEE" in cleaned:
                    inv_type = "Mutual Fund"
                elif "AIF" in cleaned:
                    inv_type = "AIF"
            return parent, inv_type

    # Automatic umbrella / trustee / AMC parent extraction for unseen brands
    auto_parent = _auto_extract_parent(cleaned)

    # Determine investor_type
    if "INSURANCE" in cleaned:
        return auto_parent or cleaned, "Insurance"
    if "MUTUAL FUND" in cleaned or "TRUSTEE" in cleaned:
        return auto_parent or cleaned, "Mutual Fund"
    if "AIF" in cleaned or "ALTERNATIVE" in cleaned:
        return auto_parent or cleaned, "AIF"
    if any(k in cleaned for k in ("PENSION", "SOVEREIGN", "MONETARY AUTHORITY", "GOVERNMENT OF")):
        return auto_parent or cleaned, "Sovereign Fund"
    if any(k in cleaned for k in ("VCC", "ICAV", "UCITS", "MASTER FUND", "OFFSHORE", "MAURITIUS", "SINGAPORE", "PLC")):
        return auto_parent or cleaned, "FPI"
    return auto_parent or cleaned, "Other"


def _fuzzy_canonical_key(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", name.upper())


def _resolve_canonical_parent(
    parent: str,
    parent_key_map: dict[str, str],
    parent_pool: list[tuple[str, str]],
) -> str:
    """Resolve a parent_entity against existing parents by alphanumeric key or high-confidence fuzzy match."""
    key = _fuzzy_canonical_key(parent)
    if not key:
        return parent
    existing = parent_key_map.get(key)
    if existing is not None:
        return existing

    if len(key) >= 10:
        best_score = 0.0
        best_parent = None
        klen = len(key)
        for cand_key, cand_parent in parent_pool:
            clen = len(cand_key)
            if clen < 10 or abs(klen - clen) > 0.12 * max(klen, clen):
                continue
            sm = SequenceMatcher(None, key, cand_key)
            if sm.quick_ratio() < 0.90:
                continue
            score = sm.ratio()
            if score > best_score:
                best_score = score
                best_parent = cand_parent
        if best_parent is not None and best_score >= 0.90:
            parent_key_map[key] = best_parent
            return best_parent

    parent_key_map[key] = parent
    parent_pool.append((key, parent))
    return parent


def resolve_step1(db_path: Path = DEFAULT_DB_PATH, out_csv: Path = DEFAULT_OUT_CSV) -> list[dict]:
    """Run Step 1 cleaning, parent grouping, and fuzzy clustering on existing DB rows."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT id, ipo_id, investor_name, normalized_investor_name,
               shares_allocated, allocation_price, allocation_amount
        FROM ipo_anchor_investors
        ORDER BY ipo_id, id
        """
    ).fetchall()
    conn.close()

    # First pass: clean and extract scheme + parent
    enriched: list[dict] = []
    canonical_pool: list[str] = []
    key_to_canonical: dict[str, str] = {}
    parent_key_map: dict[str, str] = {}
    parent_pool: list[tuple[str, str]] = []

    for r in rows:
        cleaned = clean_investor_name(r["normalized_investor_name"] or r["investor_name"])
        scheme = extract_scheme_name(cleaned)
        raw_parent, inv_type = infer_parent_and_type(cleaned)
        parent = _resolve_canonical_parent(raw_parent, parent_key_map, parent_pool)

        # Cluster near-identical scheme names (e.g. minor spacing/punctuation diffs)
        key = _fuzzy_canonical_key(scheme)
        canonical = key_to_canonical.get(key)
        match_type = "exact"
        if canonical is None:
            best_score = 0.0
            best_cand = None
            for existing in canonical_pool:
                score = SequenceMatcher(None, scheme, existing).ratio()
                if score > best_score:
                    best_score = score
                    best_cand = existing
            if best_cand is not None and best_score >= 0.93:
                canonical = best_cand
                match_type = f"fuzzy({best_score:.2f})"
            else:
                canonical = scheme
                canonical_pool.append(canonical)
                match_type = "new"
            key_to_canonical[key] = canonical

        enriched.append(
            {
                "row_id": r["id"],
                "ipo_id": r["ipo_id"],
                "raw_normalized_name": r["normalized_investor_name"],
                "cleaned_name": cleaned,
                "canonical_scheme": canonical,
                "parent_entity": parent,
                "investor_type": inv_type,
                "match_type": match_type,
                "allocation_amount": r["allocation_amount"] or 0.0,
            }
        )

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "row_id",
                "ipo_id",
                "raw_normalized_name",
                "cleaned_name",
                "canonical_scheme",
                "parent_entity",
                "investor_type",
                "match_type",
                "allocation_amount",
            ],
        )
        writer.writeheader()
        writer.writerows(enriched)

    return enriched


def ensure_anchor_mapping_schema(engine) -> None:
    """Create new mapping tables and add anchor_investor_id column if missing."""
    AnchorBase.metadata.create_all(engine)
    with engine.begin() as conn:
        cols = {
            row[1]
            for row in conn.execute(text("PRAGMA table_info(ipo_anchor_investors)")).fetchall()
        }
        if "anchor_investor_id" not in cols:
            conn.execute(
                text(
                    "ALTER TABLE ipo_anchor_investors "
                    "ADD COLUMN anchor_investor_id INTEGER REFERENCES anchor_investors(id) ON DELETE SET NULL"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_ipo_anchor_investors_anchor_investor_id "
                    "ON ipo_anchor_investors (anchor_investor_id)"
                )
            )


def resolve_investor_in_session(session: Session, raw_name: str) -> int:
    """Resolve a raw/normalized investor name to its canonical AnchorInvestorRow.id."""
    raw_key = (raw_name or "").strip()
    alias = session.execute(
        select(AnchorInvestorAliasRow).where(AnchorInvestorAliasRow.raw_normalized_name == raw_key)
    ).scalar_one_or_none()
    if alias is not None:
        return alias.anchor_investor_id

    cleaned = clean_investor_name(raw_key)
    scheme = extract_scheme_name(cleaned)
    parent, inv_type = infer_parent_and_type(cleaned)
    now = datetime.now(timezone.utc).isoformat()

    # Exact canonical match first
    investor = session.execute(
        select(AnchorInvestorRow).where(AnchorInvestorRow.canonical_name == scheme)
    ).scalar_one_or_none()
    match_method = "rule"
    confidence = 1.0

    if investor is None:
        # Fuzzy match against existing canonical names and canonicalize parent_entity
        existing_rows = session.execute(select(AnchorInvestorRow)).scalars().all()
        best_score = 0.0
        best_row = None
        slen = len(scheme)
        for cand in existing_rows:
            clen = len(cand.canonical_name)
            if abs(slen - clen) > 0.10 * max(slen, clen, 1):
                continue
            sm = SequenceMatcher(None, scheme, cand.canonical_name)
            if sm.quick_ratio() < 0.93:
                continue
            score = sm.ratio()
            if score > best_score:
                best_score = score
                best_row = cand
        if best_row is not None and best_score >= 0.93:
            investor = best_row
            match_method = "fuzzy"
            confidence = round(best_score, 4)
        else:
            parent_key_map: dict[str, str] = {}
            parent_pool: list[tuple[str, str]] = []
            for cand in existing_rows:
                if cand.parent_entity:
                    pk = _fuzzy_canonical_key(cand.parent_entity)
                    if pk and pk not in parent_key_map:
                        parent_key_map[pk] = cand.parent_entity
                        parent_pool.append((pk, cand.parent_entity))
            parent = _resolve_canonical_parent(parent, parent_key_map, parent_pool)

    if investor is None:
        investor = AnchorInvestorRow(
            canonical_name=scheme,
            parent_entity=parent,
            investor_type=inv_type,
            review_status="auto",
            created_at=now,
            updated_at=now,
        )
        session.add(investor)
        session.flush()

    session.add(
        AnchorInvestorAliasRow(
            raw_normalized_name=raw_key,
            anchor_investor_id=investor.id,
            match_method=match_method,
            confidence=confidence,
        )
    )
    session.flush()
    return investor.id


def sync_anchor_mappings(db_path: Path = DEFAULT_DB_PATH, rebuild: bool = False) -> tuple[int, int, int]:
    """Backfill anchor_investors, anchor_investor_aliases, and ipo_anchor_investors.anchor_investor_id."""
    engine = create_engine(f"sqlite:///{db_path}", pool_pre_ping=True)
    ensure_anchor_mapping_schema(engine)

    with Session(engine) as session:
        if rebuild:
            session.execute(text("UPDATE ipo_anchor_investors SET anchor_investor_id = NULL"))
            session.execute(text("DELETE FROM anchor_investor_aliases"))
            session.execute(text("DELETE FROM anchor_investors"))
            session.flush()

        rows = session.execute(select(IpoAnchorInvestorRow)).scalars().all()
        cache: dict[str, int] = {}
        linked = 0
        for row in rows:
            key = (row.normalized_investor_name or row.investor_name or "").strip()
            inv_id = cache.get(key)
            if inv_id is None:
                inv_id = resolve_investor_in_session(session, key)
                cache[key] = inv_id
            if row.anchor_investor_id != inv_id:
                row.anchor_investor_id = inv_id
                linked += 1
        session.commit()

        total_investors = session.execute(select(AnchorInvestorRow)).scalars().all()
        parent_count = len({r.parent_entity for r in total_investors})

    engine.dispose()
    return len(rows), len(total_investors), parent_count


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Sync anchor investor canonical and parent mappings.")
    parser.add_argument("--rebuild", action="store_true", help="Clear and rebuild all anchor_investors and aliases.")
    args = parser.parse_args()
    total_rows, canonical_count, parent_count = sync_anchor_mappings(rebuild=args.rebuild)
    print(f"Synced {total_rows} allocation rows -> {canonical_count} canonical investors -> {parent_count} parent groups.")


if __name__ == "__main__":
    main()
