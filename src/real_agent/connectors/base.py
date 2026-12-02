"""The interface every CRM connector implements.

To add a real CRM (Follow Up Boss, kvCORE, Lofty, HubSpot, ...), subclass
CRMConnector and map its API responses onto the types in real_agent.models.
The agent only ever talks to this interface.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date

from real_agent.models import Activity, Contact, Deal, Listing


class CRMConnector(ABC):
    name: str = "base"

    @abstractmethod
    def list_contacts(
        self,
        *,
        type: str | None = None,
        stage: str | None = None,
        query: str | None = None,
        not_contacted_since: date | None = None,
    ) -> list[Contact]:
        """Contacts matching every filter given. `query` matches name, email, tags, areas and notes."""

    @abstractmethod
    def get_contact(self, contact_id: str) -> Contact | None: ...

    @abstractmethod
    def list_activities(
        self,
        *,
        contact_id: str | None = None,
        since: date | None = None,
        limit: int | None = None,
    ) -> list[Activity]:
        """Activities, newest first."""

    @abstractmethod
    def list_listings(self, *, status: str | None = None) -> list[Listing]: ...

    @abstractmethod
    def get_listing(self, listing_id: str) -> Listing | None: ...

    @abstractmethod
    def list_deals(
        self, *, stage: str | None = None, contact_id: str | None = None
    ) -> list[Deal]: ...
