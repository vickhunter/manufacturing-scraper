import re


CRAFTS = (
    "bakery|basket_maker|blacksmith|bookbinder|brewery|cabinet_maker|candle_maker|"
    "carpenter|carpet_maker|ceramist|cheese|chocolatier|distillery|dressmaker|"
    "furniture_maker|glassblower|handicraft|jeweller|leather|metal_construction|"
    "mill|musical_instrument|optician|paper_maker|pottery|printer|saddler|"
    "sawmill|shoemaker|stonemason|tailor|textile|tinsmith|turner|weaver|winery"
)
CRAFT_TYPES = frozenset(CRAFTS.split("|"))
BUILDING_TYPES = frozenset({"industrial", "manufacture", "factory"})
OFFICE_PATTERN = "manufactur|industrial|factory"
OFFICE_TYPE = re.compile(OFFICE_PATTERN, re.I)
FACTORY_INDUSTRIES = frozenset("""
    aerospace appliances asphalt_plant automotive bakery beverages boatbuilding brewery brickworks
    cabinet_making cement chemical concrete_plant dairy distillery electronics factory food food_processing
    furniture glass grinding_mill machine_shop machinery manufacturing metal metal_processing metalworking
    mill packaging paper pharmaceutical plastics printing refinery sawmill shipyard slaughterhouse steel
    textile timber winery wood_processing
""".split())
SALVAGE_INDUSTRIES = frozenset({"auto_wrecker", "junkyard", "recycling", "scrap_yard", "waste"})
SITE_LABELS = {"factory": "Manufacturing plant", "craft": "Craft workshop", "industrial_zone": "Industrial site or zone"}


def is_manufacturing(tags):
    return bool(tags.get("name", "").strip()) and (
        tags.get("man_made") == "works"
        or "industrial" in tags
        or tags.get("craft") in CRAFT_TYPES
        or tags.get("building") in BUILDING_TYPES
        or tags.get("landuse") == "industrial"
        or "product" in tags
        or (
            tags.get("office") == "company"
            and (OFFICE_TYPE.search(tags.get("industry", "")) or OFFICE_TYPE.search(tags.get("office:type", "")))
        )
    )


def site_kind(tags):
    industrial = tags.get("industrial", "").strip().lower()
    if industrial in SALVAGE_INDUSTRIES or tags.get("amenity") == "recycling":
        return "industrial_zone"
    if tags.get("man_made") == "works" or industrial in FACTORY_INDUSTRIES or tags.get("building") in {"manufacture", "factory"}:
        return "factory"
    craft = tags.get("craft", "")
    if craft in CRAFT_TYPES or craft.endswith("_repair"):
        return "craft"
    if tags.get("product", "").strip().lower() not in {"", "yes", "no"} and not tags.get("shop"):
        return "factory"
    if is_manufacturing(tags):
        return "industrial_zone"
    return None
