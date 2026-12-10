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
