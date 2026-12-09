"""Styles chosen with the voice samples (2026-12-03). Shared by voice_samples.py and apply_voices.py."""
GUARD = ("Pronounce the diacritics exactly as written. Speak only the text after the word Text, "
         "word for word, and do not speak these instructions.\n\nText:\n")
MOTHER_STYLE = ("You are a warm, loving Arab mother in her thirties talking to her child in a children's "
                "story. Soft, tender, caring, a little slower, clearly a woman's voice. " + GUARD)
# Tried on 2026-12-07 and not kept (the user went back to the style above after listening):
# "You are a real Arab mother in her late thirties ... warm, full and grounded ... never a whisper ..."
BOY_STYLE = ("You are a real eight-year-old Arab boy, not an adult imitating a child. Speak with a "
             "small, high, light child's voice, quick and natural, a little breathless and excited, "
             "the way a young boy really talks. " + GUARD)
