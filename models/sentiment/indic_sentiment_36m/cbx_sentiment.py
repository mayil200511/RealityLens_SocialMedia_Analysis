# Copyright 2026 Cobuild Tech Private Limited
# SPDX-License-Identifier: Apache-2.0
"""CBX Indic sentiment classifier: a text in, positive / negative / neutral out.

    from cbx_sentiment import SentimentClassifier
    clf = SentimentClassifier(".")                          # folder with the model files; CPU or GPU
    clf.classify("Bahut badhiya phone hai, battery poora din chalti hai.")

`classify` takes one text (returns one result) or a list (returns a list). A result:

    {"label": "positive", "scores": {"positive": 0.9, "negative": 0.01, "neutral": 0.02}, "truncated": False}

"label" is the label with the highest score; "scores" are softmax probabilities that sum to 1. The model reads at
most 256 tokens; longer text is cut ("truncated": True).
"""
import json
from pathlib import Path

import torch
import torch.nn as nn
from safetensors.torch import load_file
from transformers import AutoConfig, AutoModel, AutoTokenizer


class _Net(nn.Module):
    def __init__(self, path, cfg):
        super().__init__()
        self.backbone = AutoModel.from_config(
            AutoConfig.from_pretrained(path, local_files_only=True), attn_implementation="sdpa"
        )
        h = self.backbone.config.hidden_size
        if cfg.get("embedding_rank"):           # factorised word table (smaller sizes)
            self.backbone.embeddings.tok_embeddings = nn.Sequential(
                nn.Embedding(self.backbone.config.vocab_size, cfg["embedding_rank"]),
                nn.Linear(cfg["embedding_rank"], h, bias=False))
        self.head = nn.Linear(h, len(cfg["labels"]))

    def forward(self, input_ids, attention_mask):
        hs = self.backbone(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state.float()
        m = attention_mask.unsqueeze(-1).float()
        return self.head((hs[:, 0] + (hs * m).sum(1) / m.sum(1).clamp(min=1)) / 2)


class SentimentClassifier:
    def __init__(self, path=".", device=None):
        path = Path(path)
        self.cfg = json.loads((path / "cbx_config.json").read_text())
        self.labels = self.cfg["labels"]
        self.max_len = self.cfg["max_len"]
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.tok = AutoTokenizer.from_pretrained(path, local_files_only=True)
        self.net = _Net(path, self.cfg)
        self.net.load_state_dict(load_file(str(path / "model.safetensors")))
        self.net.to(self.device).eval()

    @torch.inference_mode()
    def logits(self, texts, max_tokens=16384):
        """Raw logits [n][labels] in input order, and a truncated flag per text."""
        texts = list(texts)
        full = [len(x) for x in self.tok(texts, verbose=False)["input_ids"]]
        enc = self.tok(texts, truncation=True, max_length=self.max_len, verbose=False)["input_ids"]
        out = [None] * len(enc)
        order = sorted(range(len(enc)), key=lambda i: len(enc[i]))
        i = 0
        while i < len(order):
            j, n = i, 0
            while j < len(order) and (j - i + 1) * max(n, len(enc[order[j]])) <= max_tokens:
                n = max(n, len(enc[order[j]]))
                j += 1
            j = max(j, i + 1)
            idx = order[i:j]
            n = max(len(enc[k]) for k in idx)
            ids = torch.full((len(idx), n), self.tok.pad_token_id, dtype=torch.long)
            mask = torch.zeros((len(idx), n), dtype=torch.long)
            for r, k in enumerate(idx):
                ids[r, :len(enc[k])] = torch.tensor(enc[k])
                mask[r, :len(enc[k])] = 1
            lg = self.net(ids.to(self.device), mask.to(self.device)).float().cpu().tolist()
            for r, k in enumerate(idx):
                out[k] = lg[r]
            i = j
        return out, [f > self.max_len for f in full]

    def classify(self, texts):
        single = isinstance(texts, str)
        texts = [texts] if single else list(texts)
        lg, tr = self.logits(texts)
        out = []
        for row, t in zip(lg, tr):
            p = torch.softmax(torch.tensor(row), -1).tolist()
            s = dict(zip(self.labels, p))
            out.append({"label": max(s, key=s.get), "scores": {k: round(v, 4) for k, v in s.items()}, "truncated": t})
        return out[0] if single else out
