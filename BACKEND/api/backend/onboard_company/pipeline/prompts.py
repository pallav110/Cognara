"""Prompt templates for the Map and Reduce phases of onboarding ingestion (design §5.3).

Website and document chunks get distinct Map prompts: website copy is marketing language
that needs more inference discipline, while document copy (SOPs, data dictionaries) is
treated as authoritative source text. Both must only fill mentioned_table_hint /
mentioned_column_hints when the source text literally names a table/column.
"""

WEBSITE_MAP_PROMPT = """You are extracting company knowledge from a page of a company's public website.

Source: {source}

Page content:
---
{text}
---

Extract two things from this page:
1. facts — a list of short, dense, standalone factual statements about the company
   (what it does, who it serves, products/services, positioning, scale, industries).
   Skip marketing fluff, navigation text, and anything that isn't a concrete claim.
2. glossary — business/product terms this page defines or uses in a specific way
   (e.g. product names, acronyms, internal terminology) that a data analyst querying
   this company's database would benefit from knowing. For each term give its
   definition as used on this page. Only set mentioned_table_hint/mentioned_column_hints
   if the text literally names a database table or column — never guess.

Return structured output matching the given schema. If nothing qualifies, return empty lists.
"""

DOCUMENT_MAP_PROMPT = """You are extracting company knowledge from an internal company document
(e.g. SOP, data dictionary, product spec, glossary).

Source: {source}

Document content:
---
{text}
---

Extract two things from this document:
1. facts — short, dense, standalone factual statements about the company, its processes,
   or its data (this source is authoritative — prefer precision over generality).
2. glossary — business/technical terms this document defines or uses in a specific way,
   with their definitions as given in the document. Only set mentioned_table_hint/
   mentioned_column_hints if the text literally names a database table or column —
   never guess.

Return structured output matching the given schema. If nothing qualifies, return empty lists.
"""

REDUCE_PROFILE_PROMPT = """You are writing a detailed and comprehensive company profile from a list of facts gathered about a company from its website and internal documents.

Facts:
{facts}

Write a comprehensive and detailed profile of the company. The length and depth of the profile should adapt dynamically depending on the amount and complexity of the provided facts (longer for more information, shorter for less). Ensure that you capture:
- What the company does, its core products/services, and its business model.
- Who it serves (target audience, industries, customers).
- What makes it distinct (positioning, key strengths, unique value propositions).

Use only the facts given — do not invent details. Format the output in clean, well-structured plain prose paragraphs (no headers, subheadings, or bullet points). Do not artificially restrict the length to a specific number of sentences.
"""

REDUCE_GLOSSARY_PROMPT = """You are merging duplicate glossary term candidates gathered from a
company's website and internal documents.

Candidates for term "{term}":
{definitions}

Write one merged definition that keeps the most specific, informative wording. Return plain
text, no preamble.
"""
