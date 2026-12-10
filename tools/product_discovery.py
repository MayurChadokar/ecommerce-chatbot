"""Expose website product discovery as a read-only chatbot tool."""
import json

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from smart_search import SearchUnavailable


class DiscoveryInput(BaseModel):
    query: str = Field(min_length=2, max_length=300, description="Original product request, including budget and use case")
    city: str = Field(default="INDORE", min_length=1, max_length=100)


def create_product_discovery_tool(service):
    @tool("smart_discovery", args_schema=DiscoveryInput)
    def discover(query: str, city: str = "INDORE") -> str:
        """Discover catalogue products by budget, general electronics request, or shopping use case."""
        query, city = query.strip(), city.strip().upper()
        if len(query) < 2 or not city:
            return json.dumps({"products": [], "message": "Please enter a product request and city."})
        try:
            result = service.search(query, page_size=6, city=city)
        except (ValueError, SearchUnavailable) as error:
            return json.dumps({"products": [], "error": str(error)})
        return json.dumps({key: result[key] for key in
                           ("products", "alternatives", "message", "clarificationRequired")}, ensure_ascii=False)

    return discover
