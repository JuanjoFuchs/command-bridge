# Roboto (test fixture only)

The Android WebView's default sans-serif font. `scripts/layout.py --font roboto` serves it to the test page, so
the phone-width cases measure the top bar in the font the Android app shows it in, not this machine's system font.
It is never served to a real page.

- `Roboto-wdth-wght.ttf`: `ofl/roboto/Roboto[wdth,wght].ttf` from https://github.com/google/fonts, at commit
  `1c627bfa375fc51cf86fabeca4f6e08a95f0aa5c` (the latest touching `ofl/roboto` when fetched),
  sha256 `d7598e12c5dbef095ff8272cfc55da0250bd07fbdecbac8a530b9b277872a134`, unmodified.
- `OFL.txt`: its licence, the SIL Open Font License 1.1, copied unmodified from the same folder
  (sha256 `061402327a96aadb0bfb694a960ed289ecd38d383e396243831ab81feb109c41`). The OFL allows the font to be
  bundled and redistributed with software as long as this licence and its copyright notice go with it.
