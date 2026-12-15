# G1 RED→GREEN evidence — three live defects closed on `main` (2026-12-15)

**Branch:** `arena/g1-rebase-20261215` @ `7304dfd07c679536dabf9dc6785d19c2baee927c`
**Baseline (`main`):** `d364305887f7983a6394677522192860af724a6e`

Each defect below was reproduced against the **unfixed** `main` tree (RED) with the test that now
lives on the branch, and then shown green on the branch (GREEN). Nothing in the RED run was
modified to fail: the tests are the branch's own contract tests, copied unmodified onto a clean
`main` worktree. The single exception is noted inline: `test_media_handlers.py` imports the new
`bot.media_result` module, so for the RED run only that import line was replaced by the two literal
strings it exports — the assertions are unchanged.

## B1 — federation loudness adapter scaled the K-weighting numerator

`creative/federation/adapters.py` divided the BS.1770 Table 1 high-pass numerator by `a0`. The
standard fixes it at `(1, -2, 1)`; only the shelf stage divides by `a0`. Measured on `main`:

- S1 997 Hz −20 dBFS @ 48 kHz: adapter **−20.04324171163223** vs engine **−19.999964565371503**
  → **0.04327714626072776 LU**
- S2 seeded noise −20 dBFS @ 44.1 kHz: adapter **−27.60062871184581** vs engine **−27.553529493959328**
  → **0.0470992178864833 LU**
- EBU Tech 3341 anchor: adapter **−23.04324171163223** vs **−23.0** (tolerance 0.001 LU)
- high-pass numerator at 44.1 kHz: **0.9945921773542088** instead of **1.0**

RAW (main, unfixed):

```text
E   AssertionError: S1 997Hz -20dBFS 48k: adapter -20.04324171163223 engine -19.999964565371503
E   assert 0.04327714626072776 <= 1e-09
E    +  where 0.04327714626072776 = abs(-0.04327714626072776)
E   AssertionError: S2 seeded noise -20dBFS 44.1k: adapter -27.60062871184581 engine -27.553529493959328
E   assert 0.0470992178864833 <= 1e-09
E    +  where 0.0470992178864833 = abs(-0.0470992178864833)
E   assert 0.04324171163223056 <= 0.001
E    +  where 0.04324171163223056 = abs((-23.04324171163223 - -23.0))
E    +    where -23.04324171163223 = _adapter(array([[ 0.        ,  0.00921298,  0.01826927, ..., -0.02701484,\n        -0.01826927, -0.00921298],\n       [ 0.        ,  0.00921298,  0.01826927, ..., -0.02701484,\n        -0.01826927, -0.00921298]]), 48000)
E   ValueError: audio is silent below the BS.1770 absolute gate
E   AssertionError: 44100
E   assert (0.9945921773...5921773542088) == (1.0, -2.0, 1.0)
E     
E     At index 0 diff: 0.9945921773542088 != 1.0
E     Use -v to get more diff
FAILED tests/unit/creative/federation/test_loudness_pair.py::test_adapter_loudness_equals_engine_loudness[S1 997Hz -20dBFS 48k-samples0-48000]
FAILED tests/unit/creative/federation/test_loudness_pair.py::test_adapter_loudness_equals_engine_loudness[S2 seeded noise -20dBFS 44.1k-samples1-44100]
FAILED tests/unit/creative/federation/test_loudness_pair.py::test_adapter_loudness_matches_the_ebu_tech_3341_anchor
FAILED tests/unit/creative/federation/test_loudness_pair.py::test_the_absolute_gate_constant_is_bs1770s_own
FAILED tests/unit/creative/federation/test_loudness_pair.py::test_the_adapter_highpass_numerator_is_the_unscaled_one
5 failed, 1 passed, 2 warnings in 3.12s
```

GREEN (branch):

```text
-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
83 passed, 2 warnings in 4.10s
```

## B2 — `/image` and `/tts` read a key the engines never emit

Both engines return `{"success", "path", "error"}`; the handlers read `result["file_path"]`, so a
*successful* generation was answered with "❌ Image generation failed." and the file was never sent.

## B3 — the file handle leaked and exception text reached the user

A bare `open(...)` was passed to `reply_photo`/`reply_voice`, and interpolated engine errors were
sent to the user verbatim — including a filesystem path and a doubled `❌ ❌` prefix:

```text
E   assert ["❌ ❌ خطای TTS: [Errno 2] No such file or directory: '/srv/app/x.mp3'"] == ['❌ TTS failed.']
```

B2 + B3 RAW (main, unfixed) — 10 failed, 7 passed:

```text
E   AssertionError: ['❌ Image generation failed.']
/home/user/w/mainwt/tests/unit/test_media_handlers.py:178: AssertionError: ['❌ Image generation failed.']
E   IndexError: list index out of range
/home/user/w/mainwt/tests/unit/test_media_handlers.py:191: IndexError: list index out of range
E   IndexError: list index out of range
/home/user/w/mainwt/tests/unit/test_media_handlers.py:208: IndexError: list index out of range
E   AssertionError: assert ['❌ ❌ خطای API: 503'] == ['❌ خطای API: 503']
/home/user/w/mainwt/tests/unit/test_media_handlers.py:225: AssertionError: assert ['❌ ❌ خطای API: 503'] == ['❌ خطای API: 503']
E   AssertionError: assert ['❌ ❌ تولید ت...ه تلاش کنید.'] == ['❌ تولید تصو...ه تلاش کنید.']
/home/user/w/mainwt/tests/unit/test_media_handlers.py:241: AssertionError: assert ['❌ ❌ تولید ت...ه تلاش کنید.'] == ['❌ تولید تصو...ه تلاش کنید.']
E   AssertionError: assert ['❌ ❌ خطای AP...ret/path.png'] == ['❌ Image generation failed.']
/home/user/w/mainwt/tests/unit/test_media_handlers.py:282: AssertionError: assert ['❌ ❌ خطای AP...ret/path.png'] == ['❌ Image generation failed.']
E   AssertionError: ['❌ TTS failed.']
/home/user/w/mainwt/tests/unit/test_media_handlers.py:307: AssertionError: ['❌ TTS failed.']
E   IndexError: list index out of range
/home/user/w/mainwt/tests/unit/test_media_handlers.py:318: IndexError: list index out of range
E   AssertionError: assert ['❌ ❌ gTTS نص...install gTTS'] == ['❌ gTTS نصب ...install gTTS']
/home/user/w/mainwt/tests/unit/test_media_handlers.py:348: AssertionError: assert ['❌ ❌ gTTS نص...install gTTS'] == ['❌ gTTS نصب ...install gTTS']
E   assert ["❌ ❌ خطای TT...v/app/x.mp3'"] == ['❌ TTS failed.']
/home/user/w/mainwt/tests/unit/test_media_handlers.py:374: assert ["❌ ❌ خطای TT...v/app/x.mp3'"] == ['❌ TTS failed.']
E   AssertionError: {'prompt': 'a cat samurai', 'style': 'anime', 'size': 45, 'event': 'image_generated', ...}
/home/user/w/mainwt/tests/unit/test_image_cmd_contract.py:110: AssertionError: {'prompt': 'a cat samurai', 'style': 'anime', 'size': 45, 'event': 'image_generated', ...}
E   AssertionError: {'prompt': 'a cat samurai', 'style': 'anime', 'event': 'image_cache_hit', 'log_level': 'info'}
/home/user/w/mainwt/tests/unit/test_image_cmd_contract.py:110: AssertionError: {'prompt': 'a cat samurai', 'style': 'anime', 'event': 'image_cache_hit', 'log_level': 'info'}
E   AssertionError: assert 'private detail' not in '❌ خطا: private detail'
/home/user/w/mainwt/tests/unit/test_image_cmd_contract.py:145: AssertionError: assert 'private detail' not in '❌ خطا: private detail'
E   AssertionError: assert ('❌ خطا: slow' is not None and 'زمان' in '❌ خطا: slow')
/home/user/w/mainwt/tests/unit/test_image_cmd_contract.py:283: AssertionError: assert ('❌ خطا: slow' is not None and 'زمان' in '❌ خطا: slow')
E   assert 'follow_redirects=False' in 'async def generate(\n    self,\n    prompt: str,\n    *,\n    style: str = "realistic",\n    size: str = "1024x1024",...pt": prompt,\n            "style": style,\n            "size": size,\n            "error": f"❌ خطا: {e}",\n        }\n'
/home/user/w/mainwt/tests/unit/test_image_cmd_contract.py:292: assert 'follow_redirects=False' in 'async def generate(\n    self,\n    prompt: str,\n    *,\n    style: str = "realistic",\n    size: str = "1024x1024",...pt": prompt,\n            "style": style,\n            "size": size,\n            "error": f"❌ خطا: {e}",\n        }\n'
FAILED tests/unit/test_media_handlers.py::test_image_success_sends_exactly_one_photo_and_closes_the_handle
FAILED tests/unit/test_media_handlers.py::test_image_success_streams_the_real_bytes
FAILED tests/unit/test_media_handlers.py::test_image_style_prefix_is_parsed_and_the_caption_carries_the_prompt
FAILED tests/unit/test_media_handlers.py::test_image_error_beside_a_live_path_sends_no_photo
FAILED tests/unit/test_media_handlers.py::test_image_error_with_a_stale_file_on_disk_is_not_delivered
FAILED tests/unit/test_media_handlers.py::test_image_exception_text_never_reaches_the_user
FAILED tests/unit/test_media_handlers.py::test_tts_success_sends_exactly_one_voice_and_closes_the_handle
FAILED tests/unit/test_media_handlers.py::test_tts_success_streams_the_real_bytes
FAILED tests/unit/test_media_handlers.py::test_tts_failure_message_has_exactly_one_prefix
FAILED tests/unit/test_media_handlers.py::test_tts_exception_text_with_a_path_never_reaches_the_user
FAILED tests/unit/test_image_cmd_contract.py::test_cache_logs_carry_no_prompt_text[False]
FAILED tests/unit/test_image_cmd_contract.py::test_cache_logs_carry_no_prompt_text[True]
FAILED tests/unit/test_image_cmd_contract.py::test_engine_result_keys_are_the_documented_contract
FAILED tests/unit/test_image_cmd_contract.py::test_a_timeout_is_reported_as_a_timeout
FAILED tests/unit/test_image_cmd_contract.py::test_engine_refuses_to_follow_redirects_and_validates_every_hop
```

## Reproduce

```bash
git worktree add --detach /tmp/main origin/main
git show arena/g1-rebase-20261215:tests/unit/creative/federation/test_loudness_pair.py \
  > /tmp/main/tests/unit/creative/federation/test_loudness_pair.py
PYTHONPATH=src python -m pytest -q --noconftest \
  /tmp/main/tests/unit/creative/federation/test_loudness_pair.py     # RED: 5 failed
```

## Limits

Single-host, single-run measurements on synthetic signals. B1's numbers are the *difference* between
two implementations on the same samples, not a calibration against a laboratory meter; the absolute
level is anchored only by EBU Tech 3341 (tolerance 0.001 LU). The handler tests use recording
doubles for Telegram (`Update`/`Message`) — they prove what the handler sends and closes, not that
the Telegram API accepts it.
