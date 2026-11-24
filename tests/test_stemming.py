from __future__ import annotations

from pathlib import Path

from study_hub.notes import NotesStore
from study_hub.stemming import stem


def test_porter_stems():
    assert stem("neurons") == stem("neuron") == "neuron"
    assert stem("training") == stem("trained") == stem("trains") == "train"
    assert stem("decoding") == stem("decoder") == stem("decoded")
    assert stem("caresses") == "caress" and stem("ponies") == "poni" and stem("hopping") == "hop"
    assert stem("relational") == "relat" and stem("generalization") == "gener"
    assert stem("BCI") == "bci" and stem("f0") == "f0"


def test_search_matches_inflections_and_ranks_exact_first(tmp_path: Path):
    store = NotesStore(tmp_path / "notes", tmp_path / "cache")
    store.save_text("Neuro/a.md", "# A\nThe neuron fires. The neuron fires again. The neuron, the neuron.\n")
    store.save_text("Neuro/b.md", "# B\nTwo neurons here.\n")
    store.save_text("ML/c.md", "# C\nWe trained the decoder overnight.\n")
    assert [h.section.path for h in store.search("training")] == ["ML/c.md"]
    hits = [h.section.path for h in store.search("neurons")]
    assert hits == ["Neuro/b.md", "Neuro/a.md"]  # exact match first, even with fewer occurrences
    assert [h.section.path for h in store.search("neuron")][0] == "Neuro/a.md"
    assert store.search("neurons", subject="ML") == []
