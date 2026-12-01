"""
Intent similarity utilities for session memory.

Provides deterministic functions for comparing intents and deciding
whether prior clarifications are still relevant.
"""

from typing import List, Dict, Set


def jaccard(a: List[str], b: List[str]) -> float:
    """
    Calculate Jaccard similarity between two lists of strings.
    
    Args:
        a: First list of strings
        b: Second list of strings
        
    Returns:
        Jaccard similarity coefficient (0.0 to 1.0)
    """
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    
    set_a: Set[str] = {item.lower().strip() for item in a if item}
    set_b: Set[str] = {item.lower().strip() for item in b if item}
    
    intersection = set_a.intersection(set_b)
    union = set_a.union(set_b)
    
    if not union:
        return 0.0
    
    return len(intersection) / len(union)


def is_clarification_still_relevant(
    prior_intent: Dict[str, any], 
    current_intent: Dict[str, any]
) -> bool:
    """
    Deterministic relevance gate for prior clarifications.
    
    A prior clarification is still relevant if:
    1. The metric is the same (case-insensitive substring match)
    2. The key_entities have Jaccard similarity >= 0.5
    
    Args:
        prior_intent: Prior turn's structured_intent
        current_intent: Current turn's structured_intent
        
    Returns:
        True if clarification is still relevant, False otherwise
    """
    # Extract metrics
    prior_metric = prior_intent.get("metric", "")
    current_metric = current_intent.get("metric", "")
    
    # Check metric similarity (case-insensitive substring)
    if not prior_metric or not current_metric:
        return False
    
    # Normalize metrics for comparison
    prior_norm = prior_metric.lower().strip()
    current_norm = current_metric.lower().strip()
    
    # Check if one metric is a substring of the other
    if prior_norm not in current_norm and current_norm not in prior_norm:
        return False
    
    # Extract key entities
    prior_entities = prior_intent.get("key_entities", [])
    current_entities = current_intent.get("key_entities", [])
    
    # Calculate Jaccard similarity
    entity_similarity = jaccard(prior_entities, current_entities)
    
    # Apply threshold
    return entity_similarity >= 0.5
