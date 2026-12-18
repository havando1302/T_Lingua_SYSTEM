"""Conservative n-best selection using reverse source likelihood, not references."""
import math
import re
from collections import Counter


def eligible_rerank_indices(candidates, forward_scores, risks):
    """Return (baseline, contenders) that can legally win reverse reranking.

    When contenders is empty, select_faithful_candidate is guaranteed to keep
    baseline, so callers can skip reverse_source_scores completely.
    """
    if not candidates:
        raise ValueError("No translation candidates")
    best_risk = min(risks)
    eligible = [i for i, risk in enumerate(risks) if risk == best_risk and candidates[i].strip()]
    if not eligible:
        raise RuntimeError("NLLB returned empty candidates")
    baseline = max(eligible, key=lambda i: forward_scores[i])
    baseline_words = len(candidates[baseline].split())
    baseline_bag = Counter(re.findall(r"\w+", candidates[baseline].casefold()))
    contenders = [
        i for i in eligible
        if i != baseline
        and len(candidates[i].split()) >= baseline_words
        and forward_scores[i] >= forward_scores[baseline] - 0.3
        and Counter(re.findall(r"\w+", candidates[i].casefold())) != baseline_bag
    ]
    return baseline, contenders


def select_faithful_candidate(candidates, forward_scores, reverse_scores, risks, *, margin=0.50):
    """Never trade a protected fact for a better language-model score.

    Keep the forward winner unless reverse likelihood improves strongly;
    disallow further shortening as an omission remedy. Scores are model
    likelihoods, not calibrated confidence or guarantees of correctness.
    """
    baseline, contenders = eligible_rerank_indices(candidates, forward_scores, risks)
    if not contenders or len(reverse_scores) != len(candidates) or not math.isfinite(reverse_scores[baseline]):
        return baseline
    choices = [i for i in contenders
               if math.isfinite(reverse_scores[i])
               and reverse_scores[i] >= reverse_scores[baseline] + margin]
    return max(choices, key=lambda i: forward_scores[i] + reverse_scores[i]) if choices else baseline


_ENGLISH_FINITE = re.compile(
    r"\b(?:am|is|are|was|were|be|been|have|has|had|do|does|did|can|could|may|might|"
    r"must|shall|should|will|would|won't|can't|cannot|\w+ed)\b", re.IGNORECASE,
)
_ENGLISH_NOUN_PHRASE_START = re.compile(
    r"^(?:the|a|an|this|that|these|those|first|second|third|\w+['’]s)\b", re.IGNORECASE,
)


def looks_like_english_fragment(text):
    """Detect a conservative noun-phrase output with no finite predicate."""
    normalized = " ".join(text.strip().split())
    if not normalized or not _ENGLISH_NOUN_PHRASE_START.search(normalized):
        return False
    if _ENGLISH_FINITE.search(normalized):
        return False
    return bool(re.search(r"\b(?:to|at|in|on|for|from|with)\b", normalized, re.IGNORECASE))


def vietnamese_aspect_variants(text, *, max_variants=12):
    """Insert an explicit aspect marker at possible predicate boundaries.

    This is used only after English decoding produced a grammatical fragment;
    candidate selection still scores every repair against the unchanged source.
    """
    words = text.split()
    if len(words) < 3 or len(words) > max_variants + 2 or any(word.casefold() == "đã" for word in words):
        return []
    return [" ".join(words[:position] + ["đã"] + words[position:])
            for position in range(1, min(len(words), max_variants + 1))]


def select_fragment_repair(candidates, reverse_scores, risks, *, margin=0.35):
    """Choose a complete repair only with strong source-likelihood evidence."""
    if not candidates or len(candidates) != len(reverse_scores) or len(candidates) != len(risks):
        return 0
    baseline_words = len(candidates[0].split())
    best_risk = min(risks)
    eligible = [i for i in range(1, len(candidates))
                if risks[i] == best_risk and not looks_like_english_fragment(candidates[i])
                and len(candidates[i].split()) >= baseline_words
                and len(candidates[i].split()) <= baseline_words * 2
                and math.isfinite(reverse_scores[i])
                and reverse_scores[i] >= reverse_scores[0] + margin]
    # A fragment repair exists to recover missing predicates/arguments. Among
    # strongly supported candidates, prefer the one retaining more structure.
    return max(eligible, key=lambda i: (len(candidates[i].split()), reverse_scores[i])) if eligible else 0


def reverse_source_scores_batch(model, tokenizer, pairs, source_lang, target_lang, device):
    """Score p(source_i | candidate_i) across multiple segments in batched GPU passes.

    ``pairs`` is a sequence of ``(source, candidate)`` tuples. Caller holds the
    shared inference/tokenizer lock.
    """
    import torch
    if not pairs:
        return []
    previous_source = tokenizer.src_lang
    previous_target = getattr(tokenizer, "tgt_lang", None)
    result = []
    try:
        tokenizer.src_lang, tokenizer.tgt_lang = target_lang, source_lang
        max_words = max(
            max(len(src.split()), len(cand.split()))
            for src, cand in pairs
        )
        # Keep teacher-forced vocab logits bounded on 6 GB GPUs while batching
        # across sentences to eliminate per-sentence GPU launch overhead.
        batch_size = 6 if max_words <= 36 else 3 if max_words <= 56 else 2
        special = None
        for start in range(0, len(pairs), batch_size):
            chunk = pairs[start:start + batch_size]
            cands = [cand for _src, cand in chunk]
            srcs = [src for src, _cand in chunk]
            inputs = tokenizer(cands, text_target=srcs, padding=True,
                               truncation=False, return_tensors="pt").to(device)
            labels = inputs.pop("labels")
            if labels.shape[-1] > 128 or inputs["input_ids"].shape[-1] > 256:
                return []  # Bound teacher-forced vocabulary logits on small GPUs.
            if special is None or special.device != labels.device:
                special = torch.tensor(tokenizer.all_special_ids, device=labels.device)
            valid = ~torch.isin(labels, special)
            decoder_inputs = labels.new_full(labels.shape, model.config.pad_token_id)
            decoder_inputs[:, 0] = model.config.decoder_start_token_id
            decoder_inputs[:, 1:] = labels[:, :-1]
            decoder_inputs.masked_fill_(decoder_inputs == -100, model.config.pad_token_id)
            labels = labels.masked_fill(~valid, -100)
            with torch.inference_mode():
                logits = model(**inputs, decoder_input_ids=decoder_inputs, use_cache=False).logits
                losses = torch.nn.functional.cross_entropy(logits.float().transpose(1, 2), labels,
                                                          ignore_index=-100, reduction="none")
                result.extend((-(losses * valid).sum(1) / valid.sum(1).clamp(min=1)).cpu().tolist())
            del inputs, labels, logits, losses
        return result
    finally:
        tokenizer.src_lang = previous_source
        tokenizer.tgt_lang = previous_target


def reverse_source_scores(model, tokenizer, source, candidates, source_lang, target_lang, device):
    """Score p(original source | candidate) in small teacher-forced batches.

    Caller holds the shared inference/tokenizer lock. No reference translation
    or training data is consulted, and no second model is loaded.
    """
    bags = [Counter(re.findall(r"\w+", value.casefold())) for value in candidates]
    if bags and all(bag == bags[0] for bag in bags[1:]):
        return []  # Punctuation/word-order variants contain the same vocabulary.
    return reverse_source_scores_batch(
        model, tokenizer, [(source, cand) for cand in candidates],
        source_lang, target_lang, device,
    )
