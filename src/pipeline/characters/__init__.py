"""Character detection, speaker identification and fixed voice assignment for cast books (spec 038).

Reads a book's existing page records (pNNN.json) and never changes them. Everything it writes goes to
<book>/characters/: characters.json, dialogues.json, voice_mapping.json, character_analysis_report.json,
review_required.json, and cast.proposed.json (the cast.json shape speak_by_role.py already reads).

Local analysis does the work; a text LLM is an opt-in fallback for the segments it is unsure about,
behind a dry-run cost estimate and a budget cap. No audio is ever generated here.
"""

PIPELINE_VERSION = "038.1"
