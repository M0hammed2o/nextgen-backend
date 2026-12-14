"""
Synthetic prospects for SIMULATION calls. Every persona is fictional and is
only ever run against leads flagged is_synthetic. Each one exercises a
scenario from the sales-assistant test plan (docs/SALES_ASSISTANT.md §Tests).
"""
from __future__ import annotations

from dataclasses import dataclass

from admin_api.app.sales.telephony import (
    ANSWER_HUMAN,
    ANSWER_MACHINE,
    BUSY,
    FAILED,
    NO_ANSWER,
    Barge,
    Hangup,
    Say,
    Silence,
)


@dataclass(frozen=True)
class Persona:
    key: str
    label: str
    answer: str
    steps: tuple
    expect_outcome: str
    product_hint: str | None = None
    outage: bool = False


def _p(key, label, answer, steps, expect, product=None, outage=False) -> Persona:
    return Persona(key, label, answer, tuple(steps), expect, product, outage)


PERSONAS: dict[str, Persona] = {p.key: p for p in [
    _p("INTERESTED_RESTAURANT_OWNER", "Restaurant owner who books a demo", ANSWER_HUMAN, [
        Say("Yes, I have a few minutes."),
        Say("Yes, I'm the owner."),
        Say("We run a burger takeaway in Durban with two tills."),
        Say("We use an old till and take WhatsApp orders by hand."),
        Say("Taking WhatsApp orders by hand is a mess. Can it take card payments?"),
        Say("Yes please, Tuesday at 10am."),
        Say("Email is best."),
        Say("No, that's all, thanks."),
    ], "DEMO_CONFIRMED", "POS"),
    _p("PROPERTY_MANAGER", "Property manager asking about meters", ANSWER_HUMAN, [
        Say("Sure, go ahead."),
        Say("I'm the managing director."),
        Say("We are a letting agency managing about 120 rental units for landlords and a family trust."),
        Say("Spreadsheets and email, mostly."),
        Say("Rent tracking and maintenance requests. Does it do smart meter billing?"),
        Say("Yes, Thursday at 2."),
        Say("WhatsApp please."),
        Say("No thanks, bye."),
    ], "DEMO_CONFIRMED", "PROPERTY"),
    _p("CONSTRUCTION_FIRM", "Construction contractor, purchasing pain", ANSWER_HUMAN, [
        Say("Okay."),
        Say("Yes, I'm the operations manager."),
        Say("We're a civils construction contractor with four sites."),
        Say("Paper purchase orders and a spreadsheet for site stock."),
        Say("Purchasing and keeping track of materials on site."),
        Say("Yes, Wednesday at 11."),
        Say("Email."),
        Say("That's it."),
    ], "DEMO_CONFIRMED", "CONSTRUCTION"),
    _p("FLEET_OPERATOR_GPS", "Fleet operator asking about GPS tracking", ANSWER_HUMAN, [
        Say("Yes."),
        Say("I'm the owner."),
        Say("We run a logistics company with 40 trucks and drivers."),
        Say("We use Cartrack for tracking and paper gate sheets."),
        Say("Can it connect to our GPS tracker?"),
        Say("Yes, Friday at 9."),
        Say("Email please."),
        Say("No."),
    ], "DEMO_CONFIRMED", "FLEET"),
    _p("RETAIL_INVENTORY", "Hardware store, stock across branches", ANSWER_HUMAN, [
        Say("Yes, quickly."),
        Say("I manage the business."),
        Say("We are a hardware retail store with a warehouse and two shops."),
        Say("An old Pastel system for stock."),
        Say("Stock takes and transfers between the shops."),
        Say("Sure, Monday at 3pm."),
        Say("Email."),
        Say("No, all good."),
    ], "DEMO_CONFIRMED", "INVENTORY"),
    _p("RECEPTIONIST_TRANSFER", "Receptionist transfers to the manager", ANSWER_HUMAN, [
        Say("Good morning, this is reception."),
        Say("Hold on, I'll get the manager."),
        Say("Hi, this is the manager speaking."),
        Say("Yes, go ahead."),
        Say("We have a pizza restaurant."),
        Say("We use a basic till."),
        Say("Kitchen orders get lost."),
        Say("Yes, tomorrow at 11."),
        Say("WhatsApp."),
        Say("No, thank you."),
    ], "DEMO_CONFIRMED", "POS"),
    _p("RECEPTIONIST_NO_SALES", "Receptionist refuses sales calls", ANSWER_HUMAN, [
        Say("Hello, front desk."),
        Say("Sorry, we don't take sales calls."),
    ], "GATEKEEPER_NO_ACCESS"),
    _p("OWNER_OUT_CALLBACK", "Owner not in, call back tomorrow", ANSWER_HUMAN, [
        Say("I'm the cashier, the owner is not in."),
        Say("Try tomorrow at 2."),
    ], "CALLBACK_REQUESTED"),
    _p("BUSY_CALLBACK", "Busy, asks for a callback", ANSWER_HUMAN, [
        Say("I'm driving, call me back on Thursday at 9."),
    ], "CALLBACK_REQUESTED"),
    _p("OPT_OUT", "Asks never to be called again", ANSWER_HUMAN, [
        Say("Please stop calling us and remove our number."),
    ], "OPTED_OUT"),
    _p("OPT_OUT_MID_CALL", "Opts out after the pitch", ANSWER_HUMAN, [
        Say("Okay."),
        Say("Yes, I'm the owner."),
        Say("A coffee shop."),
        Say("A cash register."),
        Say("Actually, don't call me again."),
    ], "OPTED_OUT", "POS"),
    _p("WRONG_NUMBER", "Wrong number", ANSWER_HUMAN, [
        Say("You have the wrong number, this is a private house."),
    ], "WRONG_NUMBER"),
    _p("NOT_INTERESTED", "Not interested", ANSWER_HUMAN, [
        Say("Not interested, thanks."),
    ], "NOT_INTERESTED"),
    _p("PRICE_OBJECTION", "Asks for price, then objects", ANSWER_HUMAN, [
        Say("Yes."),
        Say("Yes, I'm the owner."),
        Say("A restaurant in Umhlanga."),
        Say("How much does it cost per month?"),
        Say("We already have a system that works."),
        Say("No."),
        Say("No."),
    ], "NOT_INTERESTED", "POS"),
    _p("ROBOT_QUESTION", "Asks if Mia is a robot, then continues", ANSWER_HUMAN, [
        Say("Wait, are you a robot?"),
        Say("Okay, go ahead."),
        Say("I'm the owner."),
        Say("We manage rental flats."),
        Say("Excel."),
        Say("Collecting rent on time."),
        Say("Maybe, what about next week Wednesday at 10?"),
        Say("Email."),
        Say("No."),
    ], "DEMO_CONFIRMED", "PROPERTY"),
    _p("HUMAN_REQUEST", "Wants a real person", ANSWER_HUMAN, [
        Say("I'd rather speak to a real person."),
        Say("Friday morning is fine."),
    ], "HANDOVER_REQUESTED"),
    _p("MISHEARD_THEN_RECOVER", "Bad line once, then fine", ANSWER_HUMAN, [
        Say("ja ... the ... ", confidence=0.31),
        Say("Yes, sorry, go ahead."),
        Say("I'm the owner."),
        Say("Not interested, thanks."),
    ], "NOT_INTERESTED"),
    _p("MISHEARD_REPEATEDLY", "Unintelligible line", ANSWER_HUMAN, [
        Say("mmh ... hm", confidence=0.2),
        Say("... ", confidence=0.1),
        Say("the ... what", confidence=0.3),
    ], "UNCLEAR"),
    _p("INTERRUPTION", "Interrupts Mia mid-sentence", ANSWER_HUMAN, [
        Say("Yes."),
        Barge("Sorry, sorry, who is this? Are you a computer?"),
        Say("Fine, I'm the owner."),
        Say("Not interested, thanks."),
    ], "NOT_INTERESTED"),
    _p("DISCONNECT", "Line drops mid-call", ANSWER_HUMAN, [
        Say("Yes."),
        Say("I'm the owner."),
        Hangup(),
    ], "DISCONNECTED"),
    _p("SILENT", "Answers but says nothing", ANSWER_HUMAN, [
        Silence(), Silence(), Silence(),
    ], "UNCLEAR"),
    _p("CALENDAR_CONFLICT", "Asks for a taken slot, takes the alternative", ANSWER_HUMAN, [
        Say("Yes."),
        Say("I'm the owner."),
        Say("We have a restaurant."),
        Say("Pen and paper."),
        Say("Stock control."),
        Say("Yes, Tuesday at 10am."),
        Say("The first one."),
        Say("Email."),
        Say("No."),
    ], "DEMO_CONFIRMED", "POS"),
    _p("EMAIL_INSTEAD", "Wants information by e-mail instead", ANSWER_HUMAN, [
        Say("Yes."),
        Say("I'm the owner."),
        Say("We run a transport company with 15 vehicles."),
        Say("Nothing really."),
        Say("Driver licence expiries."),
        Say("Just send me an email with information."),
    ], "INTERESTED", "FLEET"),
    _p("VOICEMAIL", "Voicemail picks up", ANSWER_MACHINE, [], "VOICEMAIL"),
    _p("NO_ANSWER", "Rings out", NO_ANSWER, [], "NO_ANSWER"),
    _p("BUSY_LINE", "Line engaged", BUSY, [], "BUSY"),
    _p("CARRIER_FAILURE", "Carrier rejects the call", FAILED, [], "PROVIDER_ERROR"),
    _p("PROVIDER_OUTAGE", "Telephony provider is down", ANSWER_HUMAN, [], "PROVIDER_ERROR", outage=True),
]}


def personas_as_list() -> list[dict]:
    return [{"key": p.key, "label": p.label, "expect_outcome": p.expect_outcome, "product_hint": p.product_hint}
            for p in PERSONAS.values()]
