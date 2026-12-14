"""Generate a realistic Gorgias-shaped snapshot for demo brands (tickets, messages, customers + Shopify orders).

Messages deliberately include PII (emails, phones, addresses, card numbers) so redaction can be seen working.
`label` on each ticket is the scenario's ground truth, handy for checking analysis accuracy offline.
"""
import json
import random
from datetime import timedelta
from pathlib import Path

from .timeutil import iso, utcnow

FIRST = ["Emma", "Liam", "Olivia", "Noah", "Ava", "Mia", "Lucas", "Sophia", "Ethan", "Isabella", "Mason",
         "Amelia", "Logan", "Harper", "Elena", "Jonas", "Chloe", "Mateo", "Zoe", "Hannah", "Wei", "Priya"]
LAST = ["Johnson", "Garcia", "Miller", "Davis", "Martinez", "Lopez", "Wilson", "Anderson", "Thomas", "Moore",
        "Martin", "Lee", "Walker", "Hall", "Young", "King", "Wright", "Schmidt", "Dubois", "Chen", "Patel"]
STREETS = ["Maple Street", "Oak Avenue", "Sunset Blvd", "Cedar Lane", "Lakeview Drive", "Pine Road", "Harbor Way"]
CITIES = [("Austin", "TX", "78701"), ("Denver", "CO", "80202"), ("Portland", "OR", "97205"), ("Boston", "MA", "02118")]

# (label, weight, customer turns, agent turns, followup)
SCENARIOS = [
    ("refund", 10,
     ["Hi, my order {order} arrived and the {product} is nothing like the photos. I want a full refund please, not store credit.",
      "Hello, I'd like to return the {product} and get my money back. It doesn't fit and the quality is poor."],
     ["Sorry to hear that! I've sent you a prepaid return label, the refund is issued once it's scanned."],
     ["It's been 2 weeks and still no refund. This is ridiculous. If I don't get my money back by Friday I'm disputing the charge with my bank."]),
    ("chargeback", 5,
     ["I was charged twice for order {order}! Card ending {card_last4}... Actually my full card is {card}. Fix this today or I'm filing a chargeback with my bank.",
      "Nobody answers my emails. I'm calling my credit card company to dispute this charge. Call me at {phone}."],
     ["I'm so sorry about this, I'm looking into the duplicate charge now."],
     []),
    ("cancellation", 7,
     ["Please cancel my subscription immediately. The last three boxes were late and I'm done.",
      "I want to cancel my membership. I found a cheaper option at {competitor} honestly."],
     ["I can help with that. Would a 30% discount on your next box change your mind?"],
     ["No thanks, just cancel it. And don't charge me again."]),
    ("churn", 6,
     ["Third time my order is late. Honestly this will be my last order from you, I'm switching to {competitor}.",
      "Really disappointed. I've been a loyal customer for 2 years and the quality has gone down. Never buying again."],
     ["I completely understand your frustration, let me make this right."],
     ["Too little too late. I'll be leaving a 1-star review too."]),
    ("damaged", 8,
     ["My {product} arrived broken, the box was crushed. Photo attached. Can you send a replacement to {address}?"],
     ["So sorry! A replacement is on its way, no need to return the damaged one."],
     ["Thank you so much, that was fast!"]),
    ("wismo", 18,
     ["Hi! Where is my order {order}? Tracking hasn't updated in 4 days.",
      "When will my package arrive? I ordered a week ago."],
     ["Thanks for reaching out! Your order is in transit and should arrive in 2-3 business days."],
     ["Got it, thanks!"]),
    ("sizing", 10,
     ["Hi, does the {product} run small? I'm usually a medium.",
      "Can I exchange my {product} for a size up? Order {order}."],
     ["It runs true to size! Happy to set up an exchange for you."],
     ["Perfect, thank you."]),
    ("address", 6,
     ["I made a mistake on my shipping address, can you change it to {address}? My number is {phone}."],
     ["Done! The address on your order has been updated."],
     []),
    ("praise", 8,
     ["Just wanted to say I love the {product}! Already ordered another one for my sister.",
      "Your customer service is amazing, thank you for helping me last week."],
     ["Thank you so much for the kind words!"],
     []),
    ("promo", 7,
     ["My discount code WELCOME15 isn't working at checkout. Can you help?"],
     ["Sorry about that! I've applied the discount manually to your order."],
     ["Thanks!"]),
    ("wrong_item", 5,
     ["I ordered the {product} in blue and got pink. Order {order}. Very frustrating since it was a gift.",
      ],
     ["Oh no, I'm sorry! I'll ship the correct colour today with express shipping."],
     ["OK. Please make sure it arrives before Saturday or I'll need a refund."]),
]
PRODUCTS = ["linen shirt", "ceramic mug set", "running shoes", "yoga mat", "wool sweater", "skincare bundle",
            "coffee subscription box", "leather wallet", "standing desk lamp", "silk pillowcase"]
COMPETITORS = ["Brightwear", "MugCo", "Stridely"]
CHANNELS = ["email", "chat", "contact_form", "instagram-direct-message"]


def _luhn_card(rng: random.Random) -> str:
    digits = [4] + [rng.randint(0, 9) for _ in range(14)]
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    digits.append((10 - total % 10) % 10)
    s = "".join(map(str, digits))
    return " ".join(s[i : i + 4] for i in range(0, 16, 4))


class Generator:
    def __init__(self, subdomain: str, seed: int = 7):
        self.subdomain = subdomain
        self.rng = random.Random(f"{subdomain}:{seed}")
        self.data = {"tickets": [], "messages": [], "customers": []}
        self.next_ticket = 100000
        self.next_message = 500000
        self.next_order = 1001

    def _fill(self, text: str, cust: dict) -> str:
        r = self.rng
        city, state, zipc = r.choice(CITIES)
        return text.format(
            order=f"#{self.next_order + r.randint(0, 3000)}", product=r.choice(PRODUCTS),
            competitor=r.choice(COMPETITORS), card=_luhn_card(r), card_last4=r.randint(1000, 9999),
            phone=f"({r.randint(201, 989)}) 555-{r.randint(1000, 9999)}",
            address=f"{r.randint(10, 9999)} {r.choice(STREETS)}, {city}, {state} {zipc}",
            name=cust["name"],
        )

    def make_customer(self) -> dict:
        r = self.rng
        first, last = r.choice(FIRST), r.choice(LAST)
        cid = 9000 + len(self.data["customers"])
        tier = r.random()
        n_orders = 0 if tier < 0.08 else 1 if tier < 0.40 else r.randint(2, 4) if tier < 0.8 else r.randint(5, 14)
        orders = []
        for _ in range(n_orders):
            created = utcnow() - timedelta(days=r.uniform(1, 420))
            orders.append({"id": 7000000 + self.next_order, "name": f"#{self.next_order}", "created_at": iso(created),
                           "total_price": f"{r.choice([29, 45, 59, 79, 99, 129, 189, 249, 349]) + r.random():.2f}",
                           "currency": "USD", "financial_status": "paid"})
            self.next_order += 1
        integrations = {}
        if tier >= 0.08 or r.random() < 0.5:
            integrations = {"6": {"__integration_type__": "shopify",
                                  "customer": {"orders_count": n_orders, "email": f"{first}.{last}@example.com".lower()},
                                  "orders": sorted(orders, key=lambda o: o["created_at"], reverse=True)}}
        cust = {"id": cid, "email": f"{first}.{last}{r.randint(1, 99)}@example.com".lower(),
                "name": f"{first} {last}", "integrations": integrations}
        self.data["customers"].append(cust)
        return cust

    def _msg(self, ticket: dict, cust: dict, body: str, when, from_agent: bool, via: str = "helpdesk") -> dict:
        when = min(when, utcnow() - timedelta(seconds=30))  # never in the future
        self.next_message += 1
        sender = ({"id": 1, "email": "support@" + self.subdomain + ".com", "name": "Alex (Support)"} if from_agent
                  else {"id": cust["id"], "email": cust["email"], "name": cust["name"]})
        m = {"id": self.next_message, "ticket_id": ticket["id"], "channel": ticket["channel"], "from_agent": from_agent,
             "via": via, "sender": sender, "body_text": body, "created_datetime": iso(when)}
        self.data["messages"].append(m)
        ticket["updated_datetime"] = iso(when)
        ticket["messages_count"] = ticket.get("messages_count", 0) + 1
        return m

    def make_ticket(self, created, cust: dict | None = None, label: str | None = None, open_ended: bool = False) -> dict:
        r = self.rng
        cust = cust or (r.choice(self.data["customers"]) if self.data["customers"] and r.random() < 0.25 else self.make_customer())
        if label:
            scen = next(s for s in SCENARIOS if s[0] == label)
        else:
            scen = r.choices(SCENARIOS, weights=[s[1] for s in SCENARIOS])[0]
        label, _, cturns, aturns, follow = scen
        self.next_ticket += 1
        t = {"id": self.next_ticket, "channel": r.choice(CHANNELS), "status": "open",
             "subject": label.replace("_", " ").title(), "customer": {"id": cust["id"], "email": cust["email"], "name": cust["name"]},
             "created_datetime": iso(created), "updated_datetime": iso(created), "messages_count": 0, "label": label}
        self.data["tickets"].append(t)
        when = created
        self._msg(t, cust, self._fill(r.choice(cturns), cust), when, False)
        if r.random() < 0.3:  # AI agent / auto-reply first
            when += timedelta(minutes=1)
            self._msg(t, cust, "Thanks for contacting us! A team member will reply within 24 hours.", when, True, via="rule")
        if not open_ended:
            when += timedelta(hours=r.uniform(1, 20))
            self._msg(t, cust, r.choice(aturns), when, True)
            if follow and r.random() < 0.75:
                when += timedelta(hours=r.uniform(2, 60))
                self._msg(t, cust, self._fill(r.choice(follow), cust), when, False)
            t["status"] = "closed" if label in ("wismo", "praise", "promo", "address", "sizing") else "open"
        return t

    def backfill(self, n_tickets: int, days: int = 90) -> None:
        for _ in range(n_tickets):
            created = utcnow() - timedelta(days=self.rng.uniform(1, days), hours=self.rng.uniform(0, 23))
            self.make_ticket(created)

    def save(self, root: str = "data/mock_gorgias") -> Path:
        path = Path(root) / f"{self.subdomain}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.data, indent=1))
        return path

    @classmethod
    def load(cls, subdomain: str, root: str = "data/mock_gorgias") -> "Generator":
        g = cls(subdomain, seed=int(utcnow().timestamp()))
        g.data = json.loads((Path(root) / f"{subdomain}.json").read_text())
        g.next_ticket = max([t["id"] for t in g.data["tickets"]] or [100000])
        g.next_message = max([m["id"] for m in g.data["messages"]] or [500000])
        g.next_order = 1001 + 50000
        return g


def generate(subdomain: str, n_tickets: int = 400, days: int = 90, root: str = "data/mock_gorgias") -> Path:
    g = Generator(subdomain)
    g.backfill(n_tickets, days)
    return g.save(root)


def simulate_live_activity(subdomain: str, root: str = "data/mock_gorgias") -> list[int]:
    """New high-risk tickets and a customer replying again on an old one, all timestamped now."""
    g = Generator.load(subdomain, root)
    now = utcnow()
    big = [c for c in g.data["customers"]
           if sum(float(o["total_price"]) for o in (c.get("integrations", {}).get("6", {}).get("orders") or [])) > 300]
    ids = []
    for label in ("chargeback", "churn", "refund", "cancellation", "wismo"):
        cust = g.rng.choice(big) if big else None
        ids.append(g.make_ticket(now - timedelta(minutes=g.rng.uniform(1, 10)), cust=cust, label=label)["id"])
    # a repeat trigger for the same customer + issue (FR-15) a few minutes later
    first = next(t for t in g.data["tickets"] if t["id"] == ids[0])
    cust = next(c for c in g.data["customers"] if c["id"] == first["customer"]["id"])
    g._msg(first, cust, "Still waiting. I've now started the dispute with my bank.", now, False)
    g.save(root)
    return ids
