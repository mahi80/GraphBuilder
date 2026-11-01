import pytest
from rdflib import Graph

from graphbuilder.ontology.export import owl_turtle, shacl_turtle
from graphbuilder.ontology.model import Ontology
from graphbuilder.ontology.seeds import load_seed
from graphbuilder.ontology.validate import coerce, validate_entity, validate_relation
from graphbuilder.pipeline.extract import locate_evidence
from graphbuilder.pipeline.ingest import Page, chunk_pages, redact_pii
from graphbuilder.pipeline.normalize import normalize_name, similarity
from graphbuilder.retrieval import classify_query_views


@pytest.fixture
def onto():
    return load_seed("bfsi")


def test_seed_inheritance(onto):
    assert onto.is_a("FinancialInstitution", "Party")
    assert "registrationNumber" in onto.all_properties("FinancialInstitution")
    assert onto.ancestors("Regulator") == ["Regulator", "Organization", "Party"]


def test_ontology_rejects_bad_structures():
    with pytest.raises(ValueError, match="unknown parent"):
        Ontology(classes=[{"name": "A", "parent": "B"}])
    with pytest.raises(ValueError, match="unknown class"):
        Ontology(classes=[{"name": "A"}], relations=[{"name": "r", "domain": "A", "range": "Z"}])
    with pytest.raises(ValueError, match="cycle"):
        Ontology(classes=[{"name": "A", "parent": "B"}, {"name": "B", "parent": "A"}])
    with pytest.raises(ValueError, match="PascalCase"):
        Ontology(classes=[{"name": "lower"}])


def test_validation(onto):
    props, errs = validate_entity(onto, "Agreement", "Loan 1", {"amount": "1,00,000", "effectiveDate": "21/04/2022"})
    assert errs == [] and props == {"amount": 100000.0, "effectiveDate": "2022-04-21"}
    _, errs = validate_entity(onto, "Agreement", "x", {"colour": "red"})
    assert "not defined" in errs[0]
    assert validate_relation(onto, "FinancialInstitution", "regulatedBy", "Regulator") == []
    assert validate_relation(onto, "Person", "offers", "FinancialProduct")
    assert coerce("yes", "boolean") is True
    with pytest.raises(ValueError):
        coerce("1.5", "integer")


def test_exports_are_valid_turtle(onto):
    g = Graph().parse(data=owl_turtle(onto), format="turtle")
    assert len(g) > 50
    s = Graph().parse(data=shacl_turtle(onto), format="turtle")
    assert len(s) > 50


def test_redaction():
    text, counts = redact_pii("PAN ABCPE1234F, card 4111 1111 1111 1111, aadhaar 2345 6789 0123, +91 9876543210, a@b.co")
    assert "ABCPE1234F" not in text and "4111" not in text and "2345" not in text and "9876543210" not in text
    assert counts == {"CARD": 1, "AADHAAR": 1, "PAN": 1, "EMAIL": 1, "PHONE": 1}


def test_chunk_offsets_point_into_document():
    paras = [f"Paragraph {i} " + "word " * 80 for i in range(20)]
    page_text = "\n\n".join(paras)
    chunks = chunk_pages([Page(1, page_text)], size=1000, overlap=100)
    assert len(chunks) > 3
    for c in chunks:
        assert page_text[c.start : c.start + 30] == c.text[:30]
        assert len(c.text) <= 1000 + 120


def test_normalize_and_similarity():
    assert normalize_name("HDFC Bank Ltd.") == normalize_name("hdfc bank limited") == "hdfc bank"
    assert similarity("SBI", "State Bank of India") >= 0.95
    assert similarity("HDFC Bank", "ICICI Bank") < 0.92


def test_locate_evidence():
    text = "HDFC Bank   is regulated\nby the RBI."
    assert locate_evidence("hdfc bank is regulated by the rbi", text) == 0
    assert locate_evidence("not here", text) is None


def test_query_views():
    assert classify_query_views("Why was the loan rejected?") == ["causal"]
    assert "temporal" in classify_query_views("Which regulation supersedes the 2019 circular?")
    assert classify_query_views("Who regulates HDFC?") == ["entity"]
