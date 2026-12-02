# Developer/publisher name matching. "Valve", "Valve Corporation" and "VALVE" are one company;
# Steam has no company IDs, only names, so they arrive as separate rows unless we match them.
# Used by init.py (merges existing duplicates) and updater.py (links new games to existing rows).

import html
import re
import unicodedata

# legal-form words that say nothing about which company it is
_SUFFIXES = {
    # not "company": it's often part of the real name ("The Game Company")
    "inc", "incorporated", "llc", "l l c", "ltd", "limited", "co", "corp", "corporation",
    "gmbh", "ag", "sa", "s a", "srl", "s r l", "sl", "spa", "bv", "b v", "nv", "oy", "ab", "as", "aps",
    "kk", "k k", "pty", "plc", "sas", "sarl", "kft", "sp z o o", "s r o", "doo", "lda", "ltda", "pte",
}


def company_key(name):
    """Comparison key for a company name, e.g. 'Valve Corporation' and 'VALVE, Inc.' -> 'valve'.

    Only legal suffixes, case, accents and punctuation are ignored: 'Valve' and 'Valve Studios'
    stay different, since that can genuinely be another company.
    """
    text = unicodedata.normalize("NFKD", html.unescape(str(name)))
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    text = re.sub(r"[^\w]+", " ", text).strip()   # punctuation -> spaces ("co., ltd." -> "co ltd")
    words = text.split()
    changed = True
    while changed and len(words) > 1:              # strip trailing suffixes, but never the whole name
        changed = False
        for size in (4, 3, 2, 1):                  # multi-word forms first ("sp z o o")
            if len(words) > size and " ".join(words[-size:]) in _SUFFIXES:
                words = words[:-size]
                changed = True
                break
    return " ".join(words) or text
