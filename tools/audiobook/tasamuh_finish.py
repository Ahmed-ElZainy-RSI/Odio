"""«التسامح» (approved pilot): the generic finishing step, with the word-timing re-anchoring limited to the
pages it was approved on (2 and 25). See tools/audiobook/finish_book.py; pronunciation and cast fixes are in
tools/audiobook/tasamuh_fixes.py."""
import sys

from finish_book import finish

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    finish("التسامح", {2, 25})
