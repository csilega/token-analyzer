# ADR-002: Return `null` for tokens that have no standalone text

- **Status:** Accepted; a later regression was found and fixed (see Consequences)
- **Evidence:** `test_tiktoken_adapter.py` (forced split-character case),
  `test_huggingface_adapter.py::test_partially_corrupted_token_is_honest_null`,
  `tests/test_properties.py` (reassembly equals the input, 200 generated examples per property)

## Context

The UI shows each token as text. In byte-level BPE (tiktoken, GPT-2), one multi-byte UTF-8
character (an accented letter, an emoji, a CJK character) can be split across two or more tokens.
None of those tokens has correct text on its own; the character exists only when their bytes are
decoded together.

Python's default `bytes.decode(errors="replace")` doesn't fail on a partial character. It silently
returns `U+FFFD` (`�`), a normal-looking string that is wrong.

## Decision

`get_token_strings()` returns `TokenString(token_id: int, text: str | None)`. `text` is `None` when
the token's bytes are not valid UTF-8 on their own.

- **tiktoken:** `decode_single_token_bytes()` plus a *strict* UTF-8 decode. Unambiguous.
- **Hugging Face:** the `tokenizers` library has no strict single-token byte decode, so a decoded
  token containing *any* `�` is treated as having no standalone text.
- **Frontend:** renders a `null` token as a distinct dimmed marker, never as blank space or a made-up
  character.

The principle: when the honest answer is "this has no meaningful value on its own," the type must be
able to say so instead of forcing a plausible but wrong `str`.

## Consequences

**Benefits**

- Nothing downstream ever displays or computes on fabricated text.
- The invariant is testable: concatenating the token bytes reproduces the input exactly (property
  tests), and every `null` is explained by a split character.

**Costs and risks**

- Every consumer must handle `null`: the API schema, the generated TypeScript types, the UI.
- **The two adapters disagree in rare cases.** If a user's text genuinely contains `�`, the Hugging
  Face adapter returns `null` for that token (a false positive); tiktoken does not. Accepted: a
  cautious `null` costs a slightly odd render, a fabricated string costs silent wrongness.
- **The heuristic is easy to "improve" into a bug.** It was once changed from
  "contains `�`" to "is entirely `�`", which sounded stricter but let `"�a�"` through as real text. A
  regression test now kills that change, and the comment describing the old heuristic was removed so
  it can't be reintroduced from it.

## Alternatives considered

- **`errors="replace"` and show `�`.** Simplest, but displays text the input never contained.
- **Diff consecutive prefix decodes** to attribute characters to tokens. Disproved by direct test: a
  `�` can appear at one step and be retracted at the next, and a token can change the output while
  adding zero characters.
- **Merge split tokens into one display unit.** Hides the real token boundaries and misreports the
  token count, which is the thing this tool exists to show.
