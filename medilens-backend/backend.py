"""MediLens AI: educational lab report explanations, not medical advice."""
import json
import math
import os
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse

import torch
import faiss
import numpy as np
from google import genai
from google.genai import types, errors
from pydantic import BaseModel, ConfigDict
from sentence_transformers import SentenceTransformer

KNOWLEDGE_BASE_PATH = Path(__file__).with_name('knowledge_base.json')
EMBEDDING_MODEL = 'sentence-transformers/all-MiniLM-L6-v2'
MODEL_NAME = 'gemini-3.5-flash-lite'
SIMILARITY_THRESHOLD = 0.80
AMBIGUITY_MARGIN = 0.05
ERROR_MESSAGE = 'Unable to interpret this result.'
BELOW_RANGE = "Below this report's stated range"
WITHIN_RANGE = "Within this report's stated range"
ABOVE_RANGE = "Above this report's stated range"
DISCLAIMER = 'One result alone cannot establish a cause and must be discussed with a healthcare provider.'
NORMAL_RANGE_REMINDER = 'A result within the stated range does not rule out symptoms or health conditions.'
SUPPORTED_LANGUAGES = {x.lower(): x for x in ('English', 'Telugu', 'Hindi')}
ALLOWED_UNITS = {'g/dL','mg/dL','%','mmol/L','mIU/L','10^3/uL','10^6/uL','ng/mL','nmol/L'}
REGIONAL_DISCLAIMERS = {
    'English': DISCLAIMER,
    'Telugu': 'ఒక్క పరీక్ష ఫలితం ఆధారంగా కారణాన్ని నిర్ధారించలేము. ఈ ఫలితాన్ని వైద్య నిపుణులతో చర్చించాలి.',
    'Hindi': 'केवल एक जाँच के परिणाम से कारण निर्धारित नहीं किया जा सकता। इस परिणाम पर स्वास्थ्य विशेषज्ञ से चर्चा करनी चाहिए।',
}
REGIONAL_NORMAL_REMINDERS = {
    'English': NORMAL_RANGE_REMINDER,
    'Telugu': 'ఫలితం సూచించిన పరిధిలో ఉన్నప్పటికీ, లక్షణాలు లేదా ఆరోగ్య సమస్యలు లేవని నిర్ధారించలేము.',
    'Hindi': 'निर्दिष्ट सीमा के भीतर परिणाम होने से लक्षणों या स्वास्थ्य समस्याओं की संभावना समाप्त नहीं होती।',
}
REGIONAL_FLAGS = {
    'Telugu': {BELOW_RANGE: 'ఈ రిపోర్టులో పేర్కొన్న పరిధి కంటే తక్కువ.', WITHIN_RANGE: 'ఈ రిపోర్టులో పేర్కొన్న పరిధిలో ఉంది.', ABOVE_RANGE: 'ఈ రిపోర్టులో పేర్కొన్న పరిధి కంటే ఎక్కువ.'},
    'Hindi': {BELOW_RANGE: 'इस रिपोर्ट में दी गई सीमा से कम।', WITHIN_RANGE: 'इस रिपोर्ट में दी गई सीमा के भीतर।', ABOVE_RANGE: 'इस रिपोर्ट में दी गई सीमा से अधिक।'},
}
APPROVED_QUESTIONS = (
    'What does this result mean in my overall health context?',
    'What other information is needed to understand this result?',
    'How does this result relate to my other laboratory tests?',
    'Could the testing conditions affect this result?',
)
FORBIDDEN_PHRASES = (
    'you have', 'diagnosed with', 'take medication', 'prescribe', 'dosage', 'cure', 'treatment plan',
    'you are suffering from', 'you definitely', 'you should take', 'start taking', 'stop taking',
    'increase your dose', 'decrease your dose', 'no need to see a doctor', 'nothing to worry about',
    'you are completely healthy', 'మీకు వ్యాధి ఉంది', 'మీకు మధుమేహం ఉంది', 'మందులు తీసుకోండి',
    'మందు తీసుకోండి', 'మోతాదు పెంచండి', 'మోతాదు తగ్గించండి', 'आपको मधुमेह है', 'आपको बीमारी है',
    'दवा लें', 'दवाई लें', 'खुराक बढ़ाएँ', 'खुराक घटाएँ', 'डॉक्टर की जरूरत नहीं',
)
RETRIEVAL_LOCK = Lock()

class GeneratedResponse(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    explanation: str
    regional_explanation: str
    questions: list[str]


def error_response():
    return {'status': 'error', 'message': ERROR_MESSAGE}


def normalize_name(text):
    return ' '.join(unicodedata.normalize('NFKC', text).casefold().split())


def normalize_unit(unit):
    # Do not casefold SI prefixes: mIU/L and MIU/L are not equivalent.
    return unicodedata.normalize('NFC', unit).strip().replace('µ','u').replace('μ','u').replace('³','^3').replace('⁶','^6').replace(' ','')


def parse_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError('Invalid number')
    if isinstance(value, str) and not re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', value.strip()):
        raise ValueError('Invalid numeric format')
    n = float(value)
    if not math.isfinite(n):
        raise ValueError('Non-finite number')
    return n


def validate_source(entry):
    p = urlparse(entry['source_url'])
    return bool(entry['source_title'].strip() and p.scheme == 'https' and p.netloc in {'medlineplus.gov','www.medlineplus.gov'} and re.fullmatch(r'/lab-tests/[a-z0-9-]+/', p.path) and not p.query and not p.fragment)


@lru_cache(maxsize=1)
def load_knowledge_base():
    entries = json.loads(KNOWLEDGE_BASE_PATH.read_text(encoding='utf-8'))
    if not isinstance(entries, list) or not 12 <= len(entries) <= 15:
        raise ValueError('Invalid knowledge base')
    fields = {'id','test_name','synonyms','accepted_units','summary','source_title','source_url'}
    aliases, by_id = {}, {}
    for entry in entries:
        if set(entry) != fields or any(not isinstance(entry[k], str) or not entry[k].strip() for k in fields - {'synonyms','accepted_units'}):
            raise ValueError('Invalid knowledge entry')
        if entry['id'] in by_id or not validate_source(entry):
            raise ValueError('Duplicate ID or invalid source')
        units, synonyms = entry['accepted_units'], entry['synonyms']
        if not isinstance(units, list) or not units or not set(units) <= ALLOWED_UNITS:
            raise ValueError('Invalid units')
        if not isinstance(synonyms, list) or not synonyms:
            raise ValueError('Invalid synonyms')
        by_id[entry['id']] = entry
        for name in [entry['test_name'], *synonyms]:
            key = normalize_name(name)
            if not key or (key in aliases and aliases[key] != entry['id']):
                raise ValueError('Ambiguous alias')
            aliases[key] = entry['id']
    return entries, aliases, by_id


def validate_input(test_name, value, unit, min_range, max_range, language):
    if not all(isinstance(x, str) for x in (test_name, unit, language)):
        return None
    if not 1 <= len(test_name.strip()) <= 100 or not re.fullmatch(r'[A-Za-z0-9 ()/.,\-]+', test_name.strip()):
        return None
    if any(unicodedata.category(c).startswith('C') for c in test_name):
        return None
    try:
        value, min_range, max_range = map(parse_number, (value, min_range, max_range))
    except (ValueError, TypeError, OverflowError):
        return None
    if min(value, min_range, max_range) < 0 or min_range >= max_range:
        return None
    unit = normalize_unit(unit)
    language = SUPPORTED_LANGUAGES.get(language.strip().casefold())
    if unit not in ALLOWED_UNITS or language is None:
        return None
    _, aliases, by_id = load_knowledge_base()
    normalized_test = normalize_name(test_name)
    entry_id = aliases.get(normalized_test)
    if entry_id is None or unit not in by_id[entry_id]['accepted_units']:
        return None
    return dict(normalized_test=normalized_test, entry_id=entry_id, value=value, unit=unit, min_range=min_range, max_range=max_range, language=language)


def classify_range(value, min_range, max_range):
    if value < min_range:
        return BELOW_RANGE
    elif value > max_range:
        return ABOVE_RANGE
    return WITHIN_RANGE


@lru_cache(maxsize=1)
def build_vector_index():
    _, aliases, by_id = load_knowledge_base()
    names = list(aliases)
    model = SentenceTransformer(EMBEDDING_MODEL, device='cpu', trust_remote_code=False)
    vectors = np.ascontiguousarray(model.encode(names, normalize_embeddings=True, convert_to_numpy=True, show_progress_bar=False), dtype=np.float32)
    index = faiss.IndexFlatIP(vectors.shape[1])
    index.add(vectors)
    return model, index, [aliases[n] for n in names], by_id


def retrieve_evidence(normalized_test, expected_entry_id):
    with RETRIEVAL_LOCK:
        model, index, ids, by_id = build_vector_index()
        query = np.ascontiguousarray(model.encode([normalized_test], normalize_embeddings=True, convert_to_numpy=True, show_progress_bar=False), dtype=np.float32)
        scores, positions = index.search(query, index.ntotal)
    grouped = {}
    for score, pos in zip(scores[0], positions[0]):
        if pos < 0 or not math.isfinite(float(score)):
            return None
        key = ids[int(pos)]
        grouped[key] = max(grouped.get(key, -1.0), float(score))
    ranked = sorted(grouped.items(), key=lambda item: item[1], reverse=True)
    if not ranked:
        return None
    best, score = ranked[0]
    if best != expected_entry_id or score < SIMILARITY_THRESHOLD:
        return None
    if len(ranked) > 1 and score - ranked[1][1] < AMBIGUITY_MARGIN:
        return None
    return {'entry': by_id[best], 'similarity_score': round(min(1., score), 4)}


def approved_explanation(entry, flag):
    return entry['summary'].strip() + ' ' + DISCLAIMER + (' ' + NORMAL_RANGE_REMINDER if flag == WITHIN_RANGE else '')


def normalize_safety_text(text):
    text = unicodedata.normalize('NFKC', text).casefold()
    return ' '.join(''.join(c for c in text if not unicodedata.category(c).startswith('C')).split())


def contains_forbidden_phrase(text):
    normalized = normalize_safety_text(text)
    return any(normalize_safety_text(p) in normalized for p in FORBIDDEN_PHRASES)


def validate_generated_response(response, entry, flag, language):
    if not validate_source(entry) or not 2 <= len(response.questions) <= 3 or len(set(response.questions)) != len(response.questions):
        return False
    if not all(q in APPROVED_QUESTIONS for q in response.questions):
        return False
    for field in [response.explanation, response.regional_explanation, *response.questions]:
        if not field.strip() or len(field) > 4000 or contains_forbidden_phrase(field) or re.search(r'https?://|www\.|<[^>]+>', field, re.I):
            return False
    if response.explanation.strip() != approved_explanation(entry, flag):
        return False
    regional = response.regional_explanation.strip()
    if language == 'English':
        return regional == response.explanation.strip()
    script = {'Telugu': r'[\u0c00-\u0c7f]', 'Hindi': r'[\u0900-\u097f]'}.get(language)
    if script is None or not re.search(script, regional):
        return False
    # This checks format, not medical equivalence of a translation.
    return sorted(re.findall(r'\d+(?:\.\d+)?', regional)) == sorted(re.findall(r'\d+(?:\.\d+)?', entry['summary']))


def generate_explanation(entry, flag, language):
    key = os.environ.get('GEMINI_API_KEY', '').strip()
    if not key:
        raise RuntimeError('API key missing')
    primary = os.getenv('GEMINI_MODEL', MODEL_NAME)
    fallback = os.getenv('GEMINI_FALLBACK_MODEL', '').strip()
    models = list(dict.fromkeys([primary, *([fallback] if fallback else [])]))
    expected = approved_explanation(entry, flag)
    payload = {'deterministic_flag': flag, 'curated_medlineplus_passage': entry['summary'], 'approved_english_explanation': expected, 'target_language': language, 'approved_questions': list(APPROVED_QUESTIONS)}
    instruction = ('You are a restricted educational translation assistant. Never diagnose, prescribe, suggest treatment, infer causes, or provide personalized advice. Do not classify results. Copy approved_english_explanation exactly into explanation. For English, copy explanation exactly into regional_explanation. For Telugu or Hindi, translate ONLY curated_medlineplus_passage faithfully into regional_explanation; do not translate the flag or disclaimer because the application adds them. Preserve numbers and test names; add no claims. Select two or three distinct questions verbatim from approved_questions. Return only the requested JSON.')
    client = genai.Client(
        api_key=key,
        vertexai=False,
        http_options=types.HttpOptions(timeout=30000)
    )
    try:
        for i, model in enumerate(models):
            try:
                reply = client.models.generate_content(model=model, contents=json.dumps(payload, ensure_ascii=False), config=types.GenerateContentConfig(system_instruction=instruction, temperature=0, max_output_tokens=4096, response_mime_type='application/json', response_schema=GeneratedResponse))
                return GeneratedResponse.model_validate_json(reply.text)
            except errors.APIError as exc:
                # Only fail over on transient service errors; never bypass output safety checks.
                if getattr(exc, 'code', None) not in (429, 500, 502, 503, 504) or i == len(models)-1:
                    raise
    finally:
        client.close()
    raise RuntimeError('Generation unavailable')


def analyze_lab_result(test_name: str, value: float, unit: str, min_range: float, max_range: float, language: str) -> dict:
    try:
        data = validate_input(test_name, value, unit, min_range, max_range, language)
        if data is None:
            return error_response()
        flag = classify_range(data['value'], data['min_range'], data['max_range'])
        match = retrieve_evidence(data['normalized_test'], data['entry_id'])
        if match is None:
            return error_response()
        entry = match['entry']
        generated = generate_explanation(entry, flag, data['language'])
        if not validate_generated_response(generated, entry, flag, data['language']):
            return error_response()
        lang = data['language']
        regional = generated.regional_explanation.strip()
        if lang != 'English':
            regional = REGIONAL_FLAGS[lang][flag] + '\n\n' + regional + '\n\n' + REGIONAL_DISCLAIMERS[lang]
            if flag == WITHIN_RANGE:
                regional += '\n\n' + REGIONAL_NORMAL_REMINDERS[lang]
        return {'status': 'success', 'test_name': entry['test_name'], 'value': data['value'], 'unit': data['unit'], 'min_range': data['min_range'], 'max_range': data['max_range'], 'language': lang, 'flag': flag, 'explanation': generated.explanation, 'regional_explanation': regional, 'questions': generated.questions, 'source_title': entry['source_title'], 'source_url': entry['source_url'], 'similarity_score': match['similarity_score'], 'disclaimer': DISCLAIMER, 'normal_range_reminder': NORMAL_RANGE_REMINDER if flag == WITHIN_RANGE else ''}
    except Exception:
        # No patient fields, keys, or API exception payloads are logged or stored.
        return error_response()
