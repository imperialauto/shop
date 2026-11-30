"""Find customers by phone number without loading every customer.

Phone numbers are stored however they were typed ("(602) 555-0100", "+16025550100", "602.555.0100"), so each
caller still decides a match in Python on the digits, exactly as before. The database first narrows the list
to stored phones that hold those digits in the same order, with anything between them
(LIKE '%6%0%2%5%5%5%0%1%0%0%'). Every phone whose digits match is in that narrower list, so the Python check
picks the same customer it would have picked from the whole table; it just reads a handful of rows instead of
all of them (every inbound text used to load every customer).

Reads only.
"""
from sqlalchemy.orm import Query, Session

from app.models import Customer


def digits_pattern(digits: str) -> str:
    """LIKE pattern: these digits in order, with anything (or nothing) before, between and after them."""
    return "%" + "%".join(digits) + "%" if digits else "%"


def phone_holds(digits: str):
    """SQL condition: the stored phone holds these digits in order. A superset of any digit match on them."""
    return Customer.phone.like(digits_pattern(digits or ""))


def candidates(db: Session, digits: str, query: Query | None = None) -> list:
    """Customers with a phone that could match these digits. The caller still checks each one's digits."""
    query = db.query(Customer) if query is None else query
    return query.filter(Customer.phone.isnot(None), phone_holds(digits)).all()
