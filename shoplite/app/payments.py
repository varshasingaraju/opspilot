"""Payments: charges the customer by calling the (pretend) bank.

BANK_TIMEOUT_MS is how long payments waits for the bank before giving up.
Set it too low and every payment fails, even though the bank is fine.
"""

from pydantic import BaseModel

from app.common import call, create_app, log

app, settings = create_app({"BANK_TIMEOUT_MS": 2000})


class Charge(BaseModel):
    order_id: str
    amount: float


@app.post("/charge")
async def charge(req: Charge):
    result = await call("bank", "POST", "/pay", settings.get("BANK_TIMEOUT_MS"), req.model_dump())
    log("INFO", "payment approved", order_id=req.order_id, amount=req.amount, transaction_id=result["transaction_id"])
    return {"paid": True, "transaction_id": result["transaction_id"]}
