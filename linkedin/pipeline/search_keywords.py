# linkedin/ml/search_keywords.py
"""LLM-based generation of LinkedIn People search keywords."""
from __future__ import annotations

import logging

import jinja2
from pydantic import BaseModel, Field

from linkedin.conf import PROMPTS_DIR

logger = logging.getLogger(__name__)


class SearchKeywords(BaseModel):
    """Structured LLM output for search keyword generation."""
    keywords: list[str] = Field(description="List of LinkedIn People search queries")


# Broad engineering-role surface for the discovery campaign. Seeded by
# `manage.py seed_search_keywords` and consumed one per search, so discovery
# does not collapse onto whichever role happened to be in the first keyword.
ROLE_KEYWORDS = [
    "software engineer",
    "software developer",
    "senior software engineer",
    "backend developer",
    "frontend developer",
    "full stack developer",
    "java developer",
    "python developer",
    "data engineer",
    "devops engineer",
    "cloud engineer",
    "site reliability engineer",
    "qa automation engineer",
    "technical lead",
    "engineering manager",
]


def generate_search_keywords(
    product_docs: str,
    campaign_objective: str,
    n_keywords: int = 10,
    exclude_keywords: list[str] | None = None,
) -> list[str]:
    """Call LLM to generate LinkedIn search keywords from campaign context.

    Returns a list of search query strings.
    """
    from pydantic_ai import Agent

    from linkedin.llm import get_llm_model, run_agent_sync

    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(PROMPTS_DIR)))
    template = env.get_template("search_keywords.j2")

    prompt = template.render(
        product_docs=product_docs,
        campaign_objective=campaign_objective,
        n_keywords=n_keywords,
        exclude_keywords=exclude_keywords or [],
    )

    agent = Agent(
        get_llm_model(),
        output_type=SearchKeywords,
        model_settings={"temperature": 0.9},
    )
    result = run_agent_sync(agent.run(prompt)).output

    logger.info("Generated %d search keywords via LLM", len(result.keywords))
    return result.keywords
