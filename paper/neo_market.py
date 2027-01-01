"""Public instrument metadata and market data. No order methods."""
import asyncio
import json
import ssl
import time

NANO = 10**9
BASE = "/rest/tinkoff.public.invest.api.contract.v1."
WS = "/ws/tinkoff.public.invest.api.contract.v1.MarketDataStreamService/MarketDataStream"


def nanos(value):
    units, nano = int(value.get("units",0)), int(value.get("nano",0))
    if units < 0 or not 0 <= nano < NANO or units+nano == 0:
        raise ValueError("invalid price")
    return units*NANO+nano


def display(tick):
    return f"{tick//NANO},{tick%NANO:09d}".rstrip("0").rstrip(",")


def increment(api, token, uid):
    for method in ("GetInstrumentBy", "GetFutureBy"):
        try:
            item = api.request(api.HOST, BASE+"InstrumentsService/"+method,
                               {"idType":"INSTRUMENT_ID_TYPE_UID","id":uid}, token)["instrument"]
            if item.get("uid") == uid and item["ticker"].upper()=="BTCUSDPERPA":
                return nanos(item["minPriceIncrement"])
        except (TypeError,KeyError,ValueError,RuntimeError,OSError):
            continue
    raise ValueError("no price increment")


async def connect_feed(api, token, uid, consume):
    from websockets.asyncio.client import connect

    class Direct(connect):
        def process_redirect(self, exc):
            return exc

    ctx = ssl.create_default_context(cafile=str(api.ROOT))
    async with Direct("wss://"+api.HOST+WS,ssl=ctx,subprotocols=["json"],
                      additional_headers={"Authorization":"Bearer "+token},
                      open_timeout=10,close_timeout=2,max_queue=128) as ws:
        for name,options in (("OrderBook",{"depth":10}), ("Trades",{})):
            await ws.send(json.dumps({"subscribe"+name+"Request":{
                "subscriptionAction":"SUBSCRIPTION_ACTION_SUBSCRIBE",
                "instruments":[dict(instrumentId=uid,**options)]}}))
        active=set()
        since=time.monotonic()
        while True:
            msg=json.loads(await asyncio.wait_for(ws.recv(),150))
            if "error" in msg:
                raise ValueError("stream error")
            for key,field in (("OrderBook","orderBookSubscriptions"),("Trades","tradeSubscriptions")):
                reply=msg.get("subscribe"+key+"Response")
                if reply is not None:
                    sub,=reply[field]
                    if sub.get("instrumentUid",uid)!=uid or sub["subscriptionStatus"]!="SUBSCRIPTION_STATUS_SUCCESS":
                        raise ValueError("subscription declined")
                    active.add(key)
            if len(active)==2:
                consume(msg,time.time())
            elif time.monotonic()-since>15:
                raise TimeoutError("subscription")
