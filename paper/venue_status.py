"""Write a local snapshot of the exchange status, without account information."""
import neo_market
import json
import os
import time
from pathlib import Path

TICKER = "BTCUSDPERPA"
FILE = Path("/run/arvi-availability/status.json")
METHOD = "/rest/tinkoff.public.invest.api.contract.v1.MarketDataService/GetTradingStatus"


def collect(api, token, metadata=None):
    matches = api.market(token, "FindInstrument", query="BTCUSDperpA")["instruments"]
    uid, = [i["uid"] for i in matches if i["ticker"].upper() == TICKER]
    if metadata is not None:
        metadata["uid"] = uid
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
        token=(credentials/"token").read_text().strip()
        meta={}
        status=collect(paper,token,meta)
        try:
            status["tick"]=neo_market.increment(paper,token,meta["uid"])
        except Exception:
            pass
        write(status)
    except Exception as exc:
        # Keep the last snapshot. The reporting process checks its age.
        print("Availability refresh skipped", type(exc).__name__)
