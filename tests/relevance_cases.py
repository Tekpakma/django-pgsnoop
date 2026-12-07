"""English relevance judgments for the synthetic logistics catalog."""

from dataclasses import dataclass

# Identifier, title, description. Contract records have titles and identifiers only.
CUSTOMERS = (
    ("EN-1001", "Apex Machinery", "Replacement bearings and hydraulic couplings for port cranes."),
    ("EN-1002", "Harbor Instruments", "Technicians calibrate depth gauges and pressure sensors."),
    ("EN-1003", "Bluewater Marine", "Engineers inspect moorings before seasonal berthing."),
    ("EN-1004", "Cold Storage Guide", "A reference for temperature-controlled shipping."),
    ("EN-1005", "Refrigerated Logistics", "A storage guide for cold rooms and perishables."),
    ("EN-1006", "Customs Clearance Handbook", "Documents and procedures for clearing goods."),
    ("EN-1007", "Border Documentation", "A handbook for customs forms and cargo clearance."),
    ("EN-1008", "Emergency Towing Service", "Dispatch teams rescue stranded vessels."),
    ("EN-1009", "Coastal Rescue Dispatch", "Emergency response and towing referrals."),
    ("EN-1010", "Marine Insurance Manual", "Policies and claims for commercial vessels."),
    (
        "EN-1011",
        "Commercial Risk Advisory",
        "An insurance manual for coastal and marine operators.",
    ),
    ("EN-1012", "Northwind Hydraulics", "Technicians repair pumps and hydraulic systems."),
    ("EN-1013", "Warehouse Safety Guide", "A training manual for forklift operators."),
    (
        "EN-1014",
        "Forklift Training Services",
        "Operator training and certification for warehouse teams.",
    ),
    (
        "EN-1015",
        "Scheduled Shipments Desk",
        "Coordinates outbound shipments and customs documents.",
    ),
)
CONTRACTS = (
    ("EN-2001", "Evergreen Offshore Agreements"),
    ("EN-2002", "Northstar Equipment Leases"),
    ("EN-2003", "Beacon Customs Guarantees"),
    ("EN-2004", "Meridian Overland Tariffs"),
    ("EN-2005", "Oakbridge Container Surcharges"),
    ("EN-2006", "Summit Export Permits"),
)
SHARED_CUSTOMER = ("EN-3001", "Amber Survey Bureau", "Acoustic surveys and seabed mapping.")
RESTRICTED_CUSTOMER = (
    "EN-9001",
    "Cobalt Mooring Registry",
    "Confidential bollard inspections and berth records.",
)


@dataclass(frozen=True, slots=True)
class Case:
    category: str
    query: str
    # The first result is the best answer. Other listed results are useful alternatives.
    expected: tuple[str, ...] = ()
    principal: int = 7


CASES = (
    Case("exact_id", "EN-1001", ("EN-1001",)),
    Case("exact_id", "en-1002", ("EN-1002",)),
    Case("exact_id", "EN-1008", ("EN-1008",)),
    Case("exact_id", "EN-1012", ("EN-1012",)),
    Case("exact_id", "EN-2001", ("EN-2001",)),
    Case("exact_id", "en-2003", ("EN-2003",)),
    Case("exact_id", "EN-2006", ("EN-2006",)),
    Case("exact_id", "EN-3001", ("EN-3001",)),
    Case("title_prefix", "apex mach", ("EN-1001",)),
    Case("title_prefix", "harbor instr", ("EN-1002",)),
    Case("title_prefix", "bluewater mar", ("EN-1003",)),
    Case("title_prefix", "cold stor", ("EN-1004",)),
    Case("title_prefix", "emergency tow", ("EN-1008",)),
    Case("title_prefix", "northwind hydr", ("EN-1012",)),
    Case("title_prefix", "evergreen offshore ag", ("EN-2001",)),
    Case("title_prefix", "amber survey", ("EN-3001",)),
    Case("inflection", "replacement bearing", ("EN-1001",)),
    Case("inflection", "hydraulic coupling", ("EN-1001",)),
    Case("inflection", "calibrating pressure sensor", ("EN-1002",)),
    Case("inflection", "seasonal berths", ("EN-1003",)),
    Case("inflection", "rescuing stranded vessel", ("EN-1008",)),
    Case("inflection", "equipment lease", ("EN-2002",)),
    Case("inflection", "offshore agreement", ("EN-2001",)),
    Case("inflection", "customs guarantee", ("EN-2003",)),
    Case("inflection", "overland tariff", ("EN-2004",)),
    Case("inflection", "container surcharge", ("EN-2005",)),
    Case("inflection", "export permit", ("EN-2006",)),
    Case("inflection", "acoustic survey", ("EN-3001",)),
    Case("typo", "apx machinery", ("EN-1001",)),
    Case("typo", "harbr instruments", ("EN-1002",)),
    Case("typo", "bluwater marine", ("EN-1003",)),
    Case("typo", "cold stroage", ("EN-1004", "EN-1005")),
    Case("typo", "customs clerance", ("EN-1006", "EN-1007")),
    Case("typo", "emergncy towing", ("EN-1008", "EN-1009")),
    Case("typo", "northwnd hydraulics", ("EN-1012",)),
    Case("typo", "forklfit operators", ("EN-1013", "EN-1014")),
    Case("typo", "northstar equpment leases", ("EN-2002",)),
    Case("phrase", "cold storage", ("EN-1004", "EN-1005")),
    Case("phrase", "customs clearance", ("EN-1006", "EN-1007")),
    Case("phrase", "emergency towing", ("EN-1008", "EN-1009")),
    Case("phrase", "insurance manual", ("EN-1010", "EN-1011")),
    Case("phrase", "storage guide for cold rooms", ("EN-1005", "EN-1004")),
    Case("phrase", "warehouse operator training", ("EN-1014", "EN-1013")),
    Case("phrase", "hydraulic systems", ("EN-1012", "EN-1001")),
    Case("phrase", "outbound shipments", ("EN-1015",)),
    Case("phrase", "pressure sensors", ("EN-1002",)),
    Case("phrase", "seabed mapping", ("EN-3001",)),
    Case("access", "acoustic surveys", ("EN-3001",)),
    Case("access", "acoustic surveys", principal=30),
    Case("access", "confidential bollard inspections"),
    Case("access", "confidential bollard inspections", ("EN-9001",), principal=30),
    Case("access", "cobalt mooring registry"),
    Case("access", "cobalt mooring registry", ("EN-9001",), principal=30),
    Case("miss", "Zyrpex Equinox"),
    Case("miss", "Orthogonal Quasar"),
)

# These model the interactive mix at scale. Their synthetic matches have no relevance grades.
LOAD_ONLY = (
    Case("wide_identifier_prefix", "CP"),
    Case("broad_full_text", "regional distribution"),
    Case("broad_full_text", "intermodal freight"),
)

CMDK_CUSTOMERS = (
    # Owner, identifier, title, alias.
    (7, "SYS-4101", "Orion Dispatch System", "DISPATCH-ORION"),
    (77, "CVX-3077", "Cipher Vault Console", "ZXQ-VKZ"),
)
CMDK_CONTRACTS = (
    (7, "SYS-4102", "Orion Dispatch System"),
    (7, "SYS-4103", "Operations Control Sierra"),
    (77, "SYS-4199", "Orion Dispatch System"),
)
CMDK_CASES = (
    Case("exact_id", "dispatch-orion", ("SYS-4101",)),
    Case("alias_prefix", "dispatch-ori", ("SYS-4101",)),
    Case("duplicate_title", "orion dispatch system", ("SYS-4102", "SYS-4101")),
    Case("duplicate_title", "orion dispatch system", ("SYS-4199",), principal=77),
    Case("title_prefix", "operations cont", ("SYS-4103",)),
    Case("word_prefix", "control sie", ("SYS-4103",)),
    Case("typo", "orion dispach", ("SYS-4102", "SYS-4101")),
    Case("exact_id", "zxq-vkz", ("CVX-3077",), principal=77),
    Case("access", "zxq-vkz"),
    Case("access", "cipher vault console"),
)
CMDK_LOAD_ONLY = (Case("sparsely_authorized_text", "intermodal freight", principal=77),)
