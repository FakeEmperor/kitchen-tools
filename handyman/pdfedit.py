from pathlib import Path

import fitz  # import PyMuPDF...for whatever reason it is called fitz

files = [
    "/Users/alisherk/Android/DCIM/Camera/Deel/cleaning.pdf",
    "/Users/alisherk/Android/DCIM/Camera/Deel/internet.pdf",
]

edits = {
    "GE21TB7604836020100002": "GE59TB7862945063400002",
    "404484296": "76 0652979",
    "შპს ბუკვიცა": "P/N ალიშერ კორიაკოვტსევ",

    # Cleaning
    "Dasuftaveba;1930753;94": "Dasuftaveba;1845136;ქიაჩელის ქუჩა, 11 N3;5",
    
    # Dates
    "2025-08-04": "2025-06-10",
    "2025-08-04": "2025-06-10",
    
    # Remove
    "MPS_TRAN_ID_2692611209": "",
    "MPS_TRAN_ID_2690945534": "",

    # Internet
    "Silknet;322430117;94": "Silknet;320419258;5"
}


for file in files:
    file = Path(file)
    doc = fitz.open(file)  # the file with the text you want to change

    for to_search, to_replace in edits.items():
        for page in doc:
            found = page.search_for(to_search)  # list of rectangles where to replace
            for item in found:
                page.add_redact_annot(item, to_replace)  # create redaction for text
                page.apply_redactions()  # apply the redaction now
                # page.insert_text(item.bl - (0, len(to_replace) - 1), to_replace)

        doc.save(f"text_change_{file.name}")