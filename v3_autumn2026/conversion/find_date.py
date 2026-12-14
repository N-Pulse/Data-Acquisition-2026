"""Print the recording date of an .xdf file.

    python find_date.py session.xdf
"""

import sys

import pyxdf

_, header = pyxdf.load_xdf(sys.argv[1])
date = header.get("info", {}).get("datetime", ["unknown"])
print(date[0] if isinstance(date, list) else date)