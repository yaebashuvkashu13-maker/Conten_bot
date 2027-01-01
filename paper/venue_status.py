"""Write a local snapshot of the exchange status, without account information."""
import json
import os
import time
from pathlib import Path

TICKER = "BTCUSDPERPA"
FILE = Path("/run/arvi-availability/status.json")
METHOD = "/rest/tinkoff.public.invest.api.contract.v1.MarketDataService/GetTradingStatus"


def collect(api, token):
    matches = api.market(token, "FindInstrument", query="BTCUSDperpA")["instruments"]
    uid, = [i["uid"] for i in matches if i["ticker"].upper() == TICKER]
    status = api.request(api.HOST, METHOD, {"instrumentId": uid}, token)
    if status.get("instrumentUid", uid) != uid:
        raise ValueError("unexpected instrument")
    def flag(key):
        value = status.get(key)
        return value if type(value) is bool else None
    state = status["tradingStatus"].removeprefix("SECURITY_TRADING_STATUS_")
    if not state.replace("_","").isalnum() or len(state)>64:
        raise ValueError("unexpected status")
    return dict(t=time.time(), state=state, limit=flag("limitOrderAvailableFlag"),
                api=flag("apiTradeAvailableFlag"))


def write(status, path=FILE):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status))
    tmp.replace(path)


if __name__ == "__main__":
    import paper
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    try:
        write(collect(paper, (credentials/"token").read_text().strip()))
    except Exception as exc:
        # Keep the last snapshot. The reporting process checks its age.
        print("Availability refresh skipped", type(exc).__name__)
