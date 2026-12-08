"""The single definition of categories and importance levels.

Both the text model prompt (tagging.py) and the Jev questions (scoring.py) are built from
these, so the two are always judged against the same rules.
"""

READER = (
    "a Vietnamese reader who follows Vietnam and world news, finance and markets, "
    "technology, and video games"
)

CATEGORIES: dict[str, str] = {
    "politics": "Government, elections, laws, decrees, policy, diplomacy",
    "world": "International conflicts, disasters and events that fit no other category",
    "finance": "Markets, stocks, gold, crypto, banking, the economy, company earnings, deals",
    "tech": "Technology, AI, gadgets, software, internet, telecom, tech companies",
    "games": "Video games, game studios, esports, gaming hardware",
    "society": "Crime, accidents, health, education, weather, transport, daily life",
    "entertainment": "Celebrities, film, music, TV, social media personalities, lifestyle",
    "sports": "Sports results and athletes (esports go under games)",
    "science": "Scientific research, space, environment, medicine research",
    "other": "Anything else",
}

# Index 0 is importance 1. Concrete examples keep models from rating everything a 4.
IMPORTANCE_LEVELS: list[str] = [
    "Trivial: celebrity gossip, lifestyle, listicles, promotions, reviews, minor local incidents",
    "Routine: normal daily reporting for a niche audience, such as one company's update, "
    "one stock's move, a game patch, a local court case",
    "Notable: significant within its field or region, such as a major product launch, a "
    "policy proposal, big-company earnings, VN-Index or S&P 500 moving 1.5-3% in a day",
    "Major: a leading national story or big industry event, such as a new law or decree "
    "affecting millions of Vietnamese, a deadly disaster, a $1B+ acquisition, a top-tier "
    "game or tech launch",
    "Historic: affects very many people nationally or globally, such as a war or major "
    "escalation, a catastrophic disaster, a market crash or VN-Index/S&P 500 moving more "
    "than 3%, a head of state change, a collapse of a major company",
]
