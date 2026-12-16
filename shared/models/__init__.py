"""
All SQLAlchemy models — import here so Alembic autogenerate discovers them.
"""

from shared.models.base import Base

from shared.models.admin import AdminUser
from shared.models.ai_emails import AiEmailCaseStudy, AiEmailImportBatch, AiEmailLead
from shared.models.analytics import DailyUsage
from shared.models.asset import Asset
from shared.models.audit import AuditEvent, MessageOutbox
from shared.models.billing_invoice import BillingInvoice
from shared.models.business import Business
from shared.models.commercial_invoice import CommercialInvoice, CommercialInvoiceLine
from shared.models.customer import ConversationSession, Customer
from shared.models.delivery import DeliveryConnection, DeliveryOrder, DeliveryWebhookEvent
from shared.models.digital_receipt import DigitalReceipt
from shared.models.external_orders import ExternalImportBatch, ExternalProductMapping
from shared.models.inventory import (
    GoodsReceipt,
    GoodsReceiptLine,
    Ingredient,
    StockMovement,
    Supplier,
)
from shared.models.loyalty import LoyaltyProgram, LoyaltyReward, LoyaltyTransaction
from shared.models.menu import MenuAddOn, MenuCategory, MenuItem
from shared.models.menu_image import BusinessMenuImage
from shared.models.message import Message
from shared.models.order import Order, OrderEvent, OrderItem
from shared.models.pos_payment import POSPaymentAllocation, POSPaymentLinkIntent
from shared.models.push_subscription import PushSubscription
from shared.models.recipe import Recipe, RecipeItem
from shared.models.specials import Special
from shared.models.stocktake import StocktakeLine, StocktakeSession
from shared.models.till import TillSession
from shared.models.usage_alert import UsageAlert
from shared.models.marketing_enquiry import MarketingEnquiry, MarketingEnquiryEvent
from shared.models.mia_email import MiaConsultationRequest, MiaEmailMessage, MiaEmailOutbox, MiaEmailThread, MiaMailboxState
from shared.models.mia_growth import MiaAiUsage, MiaControl, MiaResearchCompany, MiaResearchContact, MiaResearchRun, MiaResearchSource
from shared.models.sales_assistant import (
    SalesAppointment,
    SalesCalendarBlock,
    SalesCall,
    SalesCampaign,
    SalesCampaignLead,
    SalesConsentRecord,
    SalesLead,
    SalesLeadNote,
    SalesPreparedMessage,
    SalesQualification,
    SalesRepWorkingHours,
    SalesSettings,
    SalesSuppression,
)
from shared.models.user import AdminRefreshToken, BusinessUser, RefreshToken
from shared.models.wastage import WastageEntry
from shared.models.whatsapp_connection import WhatsAppConnection

__all__ = [
    "Base",
    "AdminUser",
    "AdminRefreshToken",
    "AiEmailCaseStudy",
    "AiEmailImportBatch",
    "AiEmailLead",
    "Asset",
    "AuditEvent",
    "BillingInvoice",
    "Business",
    "BusinessMenuImage",
    "BusinessUser",
    "CommercialInvoice",
    "CommercialInvoiceLine",
    "ConversationSession",
    "Customer",
    "DailyUsage",
    "DeliveryConnection",
    "DeliveryOrder",
    "DeliveryWebhookEvent",
    "DigitalReceipt",
    "ExternalImportBatch",
    "ExternalProductMapping",
    "GoodsReceipt",
    "GoodsReceiptLine",
    "Ingredient",
    "LoyaltyProgram",
    "LoyaltyReward",
    "LoyaltyTransaction",
    "MenuAddOn",
    "MenuCategory",
    "MarketingEnquiry",
    "MarketingEnquiryEvent",
    "MenuItem",
    "Message",
    "MessageOutbox",
    "Order",
    "OrderEvent",
    "OrderItem",
    "POSPaymentAllocation",
    "POSPaymentLinkIntent",
    "PushSubscription",
    "Recipe",
    "RecipeItem",
    "RefreshToken",
    "Special",
    "StockMovement",
    "StocktakeLine",
    "StocktakeSession",
    "Supplier",
    "TillSession",
    "UsageAlert",
    "WastageEntry",
    "WhatsAppConnection",
]
