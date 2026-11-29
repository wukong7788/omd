"""Multi-taxonomy XBRL fundamental concept maps and tag indexes for SEC bulk/companyfacts."""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from types import MappingProxyType

_SUPPORTED_NAMESPACES = ("us-gaap", "ifrs-full", "dei")

SEC_MULTI_TAXONOMY_CONCEPTS_VERSION = "sec-multi-taxonomy-fundamentals-v2"
SEC_CANONICAL_IFRS_REVENUE_PRIORITY = ("Revenue",)
SEC_CANONICAL_IFRS_CONCEPTS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "REVENUE": (
            "Revenue",
            "RevenueFromContractsWithCustomers",
            "RevenueFromSaleOfGoods",
        ),
        "GROSS_PROFIT": ("GrossProfit",),
        "OPERATING_INCOME": ("ProfitLossFromOperatingActivities",),
        "GAAP_DILUTED_EPS": ("DilutedEarningsLossPerShare",),
    }
)

# Notes on specific concept semantics:
# - ``sbc`` prefers ``ShareBasedCompensation`` over
#   ``AllocatedShareBasedCompensationExpense`` because footnote allocations can
#   carry rounding or scale anomalies across US-GAAP filers; under IFRS,
#   ``ExpenseFromSharebasedPaymentTransactionsWithEmployees`` takes priority
#   over cash-flow ``AdjustmentsForSharebasedPayments``.
# - ``amortization_of_intangibles`` strictly excludes forward amortization
#   schedule tags (e.g. ``FiniteLivedIntangibleAssetsAmortizationExpenseNextTwelveMonths``
#   / ``YearTwo..Five``).
# - ``cash_and_equivalents`` prefers ``CashCashEquivalentsAndShortTermInvestments``
#   under US-GAAP (meaning short-term investments are included when reported
#   under that combined tag), falling back to
#   ``CashAndCashEquivalentsAtCarryingValue`` and ``Cash``.
SEC_FUNDAMENTAL_CONCEPTS: Mapping[str, Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "revenue": MappingProxyType(
            {
                "us-gaap": (
                    "Revenues",
                    "RevenueFromContractWithCustomerExcludingAssessedTax",
                    "RevenueFromContractWithCustomerIncludingAssessedTax",
                    "SalesRevenueNet",
                ),
                "ifrs-full": (
                    "Revenue",
                    "RevenueFromContractsWithCustomers",
                    "RevenueFromSaleOfGoods",
                ),
            }
        ),
        "gross_profit": MappingProxyType(
            {"us-gaap": ("GrossProfit",), "ifrs-full": ("GrossProfit",)}
        ),
        "cost_of_revenue": MappingProxyType(
            {
                "us-gaap": (
                    "CostOfRevenue",
                    "CostOfGoodsAndServicesSold",
                    "CostOfGoodsSold",
                    "CostOfServices",
                ),
                "ifrs-full": ("CostOfSales",),
            }
        ),
        "operating_income": MappingProxyType(
            {
                "us-gaap": ("OperatingIncomeLoss",),
                "ifrs-full": ("ProfitLossFromOperatingActivities",),
            }
        ),
        "net_income": MappingProxyType(
            {
                "us-gaap": (
                    "NetIncomeLoss",
                    "ProfitLoss",
                    "NetIncomeLossAvailableToCommonStockholdersBasic",
                ),
                "ifrs-full": ("ProfitLoss", "ProfitLossAttributableToOwnersOfParent"),
            }
        ),
        "ocf": MappingProxyType(
            {
                "us-gaap": (
                    "NetCashProvidedByUsedInOperatingActivities",
                    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
                ),
                "ifrs-full": ("CashFlowsFromUsedInOperatingActivities",),
            }
        ),
        "capex": MappingProxyType(
            {
                "us-gaap": (
                    "PaymentsToAcquirePropertyPlantAndEquipment",
                    "PaymentsToAcquireProductiveAssets",
                ),
                "ifrs-full": (
                    "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
                    "PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsClassifiedAsInvestingActivities",
                ),
            }
        ),
        "rnd": MappingProxyType(
            {
                "us-gaap": (
                    "ResearchAndDevelopmentExpense",
                    "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost",
                ),
                "ifrs-full": ("ResearchAndDevelopmentExpense",),
            }
        ),
        "sbc": MappingProxyType(
            {
                "us-gaap": (
                    "ShareBasedCompensation",
                    "AllocatedShareBasedCompensationExpense",
                ),
                "ifrs-full": (
                    "ExpenseFromSharebasedPaymentTransactionsWithEmployees",
                    "AdjustmentsForSharebasedPayments",
                ),
            }
        ),
        "amortization_of_intangibles": MappingProxyType(
            {
                "us-gaap": (
                    "AmortizationOfIntangibleAssets",
                    "AmortizationOfAcquiredIntangibleAssets",
                ),
                "ifrs-full": (
                    "AmortisationIntangibleAssetsOtherThanGoodwill",
                    "AmortisationExpense",
                    "AdjustmentsForAmortisationExpense",
                ),
            }
        ),
        "total_assets": MappingProxyType({"us-gaap": ("Assets",), "ifrs-full": ("Assets",)}),
        "total_debt": MappingProxyType(
            {
                "us-gaap": (
                    "DebtAndCapitalLeaseObligations",
                    "LongTermDebtAndCapitalLeaseObligations",
                    "LongTermDebt",
                    "LongTermDebtNoncurrent",
                    "DebtCurrent",
                    "ShortTermBorrowings",
                    "LongTermDebtCurrent",
                ),
                "ifrs-full": (
                    "Borrowings",
                    "NoncurrentPortionOfNoncurrentBorrowings",
                    "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings",
                ),
            }
        ),
        "cash_and_equivalents": MappingProxyType(
            {
                "us-gaap": (
                    "CashCashEquivalentsAndShortTermInvestments",
                    "CashAndCashEquivalentsAtCarryingValue",
                    "Cash",
                ),
                "ifrs-full": ("CashAndCashEquivalents",),
            }
        ),
        "diluted_shares": MappingProxyType(
            {
                "us-gaap": ("WeightedAverageNumberOfDilutedSharesOutstanding",),
                "ifrs-full": ("AdjustedWeightedAverageShares", "WeightedAverageShares"),
            }
        ),
        "eps_diluted": MappingProxyType(
            {
                "us-gaap": ("EarningsPerShareDiluted",),
                "ifrs-full": ("DilutedEarningsLossPerShare",),
            }
        ),
        "dei_common_shares_outstanding": MappingProxyType(
            {"dei": ("EntityCommonStockSharesOutstanding",)}
        ),
    }
)


class SecFundamentalMetric(str, Enum):
    REVENUE = "revenue"
    GROSS_PROFIT = "gross_profit"
    COST_OF_REVENUE = "cost_of_revenue"
    OPERATING_INCOME = "operating_income"
    NET_INCOME = "net_income"
    OCF = "ocf"
    CAPEX = "capex"
    RND = "rnd"
    SBC = "sbc"
    AMORTIZATION_OF_INTANGIBLES = "amortization_of_intangibles"
    TOTAL_ASSETS = "total_assets"
    TOTAL_DEBT = "total_debt"
    CASH_AND_EQUIVALENTS = "cash_and_equivalents"
    DILUTED_SHARES = "diluted_shares"
    EPS_DILUTED = "eps_diluted"
    DEI_COMMON_SHARES_OUTSTANDING = "dei_common_shares_outstanding"


_INSTANT_FUNDAMENTAL_METRICS = frozenset(
    {
        "total_assets",
        "total_debt",
        "cash_and_equivalents",
        "dei_common_shares_outstanding",
    }
)
_INSTANT_TAGS_BY_NS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        ns: frozenset(
            tag
            for metric in _INSTANT_FUNDAMENTAL_METRICS
            for tag in SEC_FUNDAMENTAL_CONCEPTS[metric].get(ns, ())
        )
        for ns in _SUPPORTED_NAMESPACES
    }
)
_PARSED_TAGS_BY_NS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        ns: tuple(
            sorted(
                {tag for ns_map in SEC_FUNDAMENTAL_CONCEPTS.values() for tag in ns_map.get(ns, ())}
            )
        )
        for ns in _SUPPORTED_NAMESPACES
    }
)

__all__ = [
    "SEC_CANONICAL_IFRS_CONCEPTS",
    "SEC_CANONICAL_IFRS_REVENUE_PRIORITY",
    "SEC_FUNDAMENTAL_CONCEPTS",
    "SEC_MULTI_TAXONOMY_CONCEPTS_VERSION",
    "_INSTANT_FUNDAMENTAL_METRICS",
    "_INSTANT_TAGS_BY_NS",
    "_PARSED_TAGS_BY_NS",
    "_SUPPORTED_NAMESPACES",
    "SecFundamentalMetric",
]
