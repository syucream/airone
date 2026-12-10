"""Differential test: the in-memory search engine against a real Elasticsearch.

Lite mode (``airone/lib/es_inmemory.py``) claims to be a faithful stand-in for
the cluster for every query Pagoda builds. This test checks that claim by
generating random index documents and random search inputs with Hypothesis,
building the query with the production query builders, and requiring both
engines to return the same set of entry ids.

It needs a reachable Elasticsearch, so it only runs when
``AIRONE_ES_DIFFERENTIAL=1`` is set.
"""

import os
import unittest
from types import SimpleNamespace
from typing import Any

from django.test import SimpleTestCase
from hypothesis import HealthCheck, event, given, note, settings
from hypothesis import strategies as st

from airone.lib.elasticsearch import (
    ESS,
    AttrHint,
    EntryFilterKey,
    EntryHint,
    FilterKey,
    InMemoryESS,
    make_query,
    make_query_for_simple,
)

INDEX = "aiv_es_differential"
ENTITY_IDS = [1, 2]
ATTR_NAMES = ["s", "t", "d"]
MAX_EXAMPLES = int(os.environ.get("AIRONE_ES_DIFFERENTIAL_EXAMPLES", "200"))

# A tiny alphabet keeps collisions between documents and keywords likely, and
# includes every character with a special meaning in the search syntax or in
# Lucene regular expressions.
ALPHABET = list("aAbZ0 -_.") + ["あ", "ß", "İ", "*", "\\", "|", "&", "^", "$", "~", "<", ">", "/"]
text = st.text(alphabet=ALPHABET, max_size=5)
dates = st.sampled_from(
    ["2024-01-01", "2024-01-02", "2024-02-29", "2024-01-01T09:00:00+09:00", "2023/12/31"]
)
keyword = st.one_of(
    text,
    dates,
    st.builds(lambda op, d: op + d, st.sampled_from(["<", ">"]), dates),
    st.builds(lambda a, b: f"{a}~{b}", dates, dates),
    st.builds(lambda a, b: f"{a}|{b}", text, text),
    st.builds(lambda a, b: f"{a}&{b}", text, text),
)


@st.composite
def attribute(draw: st.DrawFn) -> dict[str, Any]:
    name = draw(st.sampled_from(ATTR_NAMES))
    if name == "d":
        date_value = draw(st.one_of(st.none(), dates.filter(lambda v: "/" not in v)))
        value = ""
    else:
        date_value = None
        value = draw(text)
    return {
        "name": name,
        "type": 2,
        "key": "",
        "value": value,
        "date_value": date_value,
        "referral_id": "",
        "boolean": False,
        "is_readable": True,
    }


@st.composite
def document(draw: st.DrawFn) -> dict[str, Any]:
    # Mostly the first entity, so the entity filter usually keeps documents.
    entity_id = draw(st.sampled_from([1, 1, 1, 2]))
    referrals = draw(
        st.lists(
            st.builds(
                lambda i, n, s: {"id": i, "name": n, "schema": {"id": s, "name": f"m{s}"}},
                st.integers(100, 105),
                text,
                st.sampled_from(ENTITY_IDS),
            ),
            max_size=2,
        )
    )
    return {
        "entity": {"id": entity_id, "name": f"e{entity_id}"},
        "name": draw(text),
        "attr": draw(st.lists(attribute(), max_size=3)),
        "referrals": referrals,
        "is_readable": True,
    }


def keywords_for(docs: list[dict[str, Any]]) -> st.SearchStrategy[str]:
    """Bias keywords towards fragments of the indexed values so queries hit."""
    values = [d["name"] for d in docs]
    values += [a["value"] for d in docs for a in d["attr"] if a["value"]]
    values += [a["date_value"] for d in docs for a in d["attr"] if a["date_value"]]
    values += [r["name"] for d in docs for r in d["referrals"]]
    values = [v for v in values if v]
    if not values:
        return keyword

    @st.composite
    def fragment(draw: st.DrawFn) -> str:
        value = draw(st.sampled_from(values))
        start = draw(st.integers(0, len(value)))
        end = draw(st.integers(start, len(value)))
        prefix = "^" if start == 0 and draw(st.booleans()) else ""
        suffix = "$" if end == len(value) and draw(st.booleans()) else ""
        return prefix + value[start:end] + suffix

    return st.one_of(keyword, fragment(), st.builds(lambda a, b: f"{a}|{b}", fragment(), text))


@st.composite
def advanced_search(draw: st.DrawFn, keyword: st.SearchStrategy[str]) -> dict[str, Any]:
    hint_attrs = [
        AttrHint(
            name=name,
            keyword=draw(st.one_of(st.none(), keyword)),
            filter_key=draw(
                st.sampled_from(
                    [
                        None,
                        FilterKey.CLEARED,
                        FilterKey.EMPTY,
                        FilterKey.NON_EMPTY,
                        FilterKey.TEXT_CONTAINED,
                        FilterKey.TEXT_NOT_CONTAINED,
                    ]
                )
            ),
            exact_match=draw(st.sampled_from([None, True])),
        )
        for name in draw(st.lists(st.sampled_from(ATTR_NAMES), max_size=2, unique=True))
    ]
    hint_entry = draw(
        st.one_of(
            st.none(),
            st.builds(
                EntryHint,
                keyword=keyword,
                filter_key=st.sampled_from(
                    [EntryFilterKey.TEXT_CONTAINED, EntryFilterKey.TEXT_NOT_CONTAINED]
                ),
            ),
        )
    )
    return {
        "hint_entity": SimpleNamespace(id=draw(st.sampled_from([1, 1, 1, 2]))),
        "hint_attrs": hint_attrs,
        "entry_name": draw(st.one_of(st.none(), keyword)),
        "hint_referral": draw(st.one_of(st.none(), keyword)),
        "hint_referral_entity_id": draw(st.one_of(st.none(), st.sampled_from(ENTITY_IDS))),
        "hint_entry": hint_entry,
        "allow_missing_attributes": draw(st.booleans()),
        "exclude_referrals": draw(st.lists(st.sampled_from(ENTITY_IDS), max_size=1)),
        "include_referrals": draw(st.lists(st.sampled_from(ENTITY_IDS), max_size=1)),
    }


@unittest.skipUnless(os.environ.get("AIRONE_ES_DIFFERENTIAL"), "needs a real Elasticsearch")
class InMemoryVsRealElasticsearchTest(SimpleTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.real = ESS(index=INDEX)
        cls.real.recreate_index()
        cls.fake = InMemoryESS(index=INDEX)
        cls.fake.recreate_index()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.real.indices.delete(index=INDEX, ignore_unavailable=True)
        super().tearDownClass()

    def _load(self, docs: list[dict[str, Any]]) -> None:
        for engine in (self.real, self.fake):
            engine.delete_by_query(index=INDEX, query={"match_all": {}}, refresh=True)
            if docs:
                ops: list[dict[str, Any]] = []
                for i, doc in enumerate(docs, start=1):
                    ops.append({"index": {"_id": str(i)}})
                    ops.append(doc)
                engine.bulk(index=INDEX, operations=ops, refresh=True)
            engine.indices.refresh(index=INDEX)

    def _ids(self, engine: ESS, body: dict[str, Any]) -> list[str]:
        # Go through the same entry point production code uses.
        res = engine.search_entries(body, size=1000)
        return [hit["_id"] for hit in res["hits"]["hits"]]

    def _search(self, engine: ESS, body: dict[str, Any]) -> list[str] | Exception:
        try:
            return sorted(self._ids(engine, body))
        except Exception as e:
            return e

    def _compare(self, docs: list[dict[str, Any]], body: dict[str, Any]) -> None:
        note(f"docs={docs}")
        note(f"body={body}")
        expected = self._search(self.real, body)
        actual = self._search(self.fake, body)
        note(f"real={expected!r} inmemory={actual!r}")

        # A query the cluster rejects must be rejected in lite mode as well,
        # or lite mode turns a server error into a quietly empty result.
        self.assertEqual(isinstance(actual, Exception), isinstance(expected, Exception))
        if isinstance(expected, Exception):
            event("rejected by both")
            return
        event(f"hits={min(len(expected), 3)}{'+' if len(expected) >= 3 else ''}")
        self.assertEqual(actual, expected)

    @settings(
        max_examples=MAX_EXAMPLES,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(docs=st.lists(document(), max_size=6), data=st.data())
    def test_advanced_search(self, docs: list[dict[str, Any]], data: st.DataObject) -> None:
        params = data.draw(advanced_search(keywords_for(docs)))
        self._load(docs)
        self._compare(docs, make_query(**params))

    @settings(
        max_examples=MAX_EXAMPLES,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(
        docs=st.lists(document(), max_size=6),
        data=st.data(),
        entity=st.sampled_from([None, "e1"]),
    )
    def test_simple_search(
        self, docs: list[dict[str, Any]], data: st.DataObject, entity: str | None
    ) -> None:
        hint = data.draw(keywords_for(docs).filter(bool))
        self._load(docs)
        body = make_query_for_simple(hint, entity, [], 0)
        body.pop("from")
        self._compare(docs, body)
