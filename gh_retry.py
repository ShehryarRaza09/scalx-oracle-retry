"""GitHub Actions runner for oracle_retry.py: one try per run; if the server exists, write ready.txt (no IP printed)."""
import json, os, re, sys, urllib.parse, urllib.request
import oracle_retry as R
import oci
R.oci = oci


def tell(msg):
    open("ready.txt", "w").write("ready")
    ph, key = os.environ.get("WA_PHONE"), os.environ.get("WA_KEY")
    if ph and key:
        q = urllib.parse.urlencode({"phone": ph, "text": "ScalX: Oracle server is READY. Tell Claude 'cloud run'.", "apikey": key})
        try:
            urllib.request.urlopen("https://api.callmebot.com/whatsapp.php?" + q, timeout=20).read()
        except Exception as e:
            print("whatsapp failed:", type(e).__name__)


R.tell = tell
R.main()
log = R.LOG.read_text(encoding="utf-8").splitlines() if R.LOG.exists() else []
for line in log[-4:]:
    line = line.split(" SERVER READY")[0] + (" SERVER READY" if "SERVER READY" in line else "")
    print(re.sub(r"ocid1\.[\w.\-]+", "ocid1...", line))      # public logs: hide Oracle ids
