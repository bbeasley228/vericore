# Miner Output Schema

## Overview

This document describes the exact schema of a miner's output per request from validators or other requesters in the Vericore subnet.

---

## Response Structure

### Top-Level Response: `VericoreSynapse`

The miner returns a `VericoreSynapse` object (which extends Bittensor's `bt.Synapse`). This is the complete response object.

```python
class VericoreSynapse(bt.Synapse):
    request_id: str = None                    # Request identifier (set by validator)
    statement: str                            # The statement to fact-check (input)
    sources: typing.List[str] = []            # Optional preferred sources (input)
    veridex_response: typing.Optional[typing.List[SourceEvidence]] = None  # Miner's output
```

**Key Field for Miner Output:**
- `veridex_response`: A list of `SourceEvidence` objects (the actual evidence returned by the miner)

---

## Evidence Items: `SourceEvidence`

Each piece of evidence is a `SourceEvidence` NamedTuple:

```python
class SourceEvidence(typing.NamedTuple):
    url: str              # Required: HTTPS URL of the source webpage
    excerpt: str = ""     # Optional: Exact text snippet from that page
```

### Field Details

#### `url` (Required)
- **Type**: `str`
- **Format**: Must be a valid HTTPS URL
- **Requirements**:
  - Must use HTTPS protocol (not HTTP)
  - Must be accessible/valid
  - Should point to an authoritative source
  - Cannot be a search engine URL (e.g., `google.com/search?q=...`)
  - Cannot be a search results page

**Examples:**
```python
✅ Valid: "https://www.nasa.gov/climate-change"
✅ Valid: "https://www.ipcc.ch/report/ar6/wg1/"
❌ Invalid: "http://example.com"  # Not HTTPS
❌ Invalid: "https://www.google.com/search?q=climate"  # Search engine
```

#### `excerpt` (Optional)
- **Type**: `str`
- **Default**: `""` (empty string)
- **Requirements**:
  - Must be at least 5 words (if provided)
  - Must actually exist on the referenced webpage
  - Should directly relate to the statement (support or contradict)
  - Cannot be too similar to the original statement
  - Should be a precise quote from the page

**Examples:**
```python
✅ Valid: "Earth's average surface temperature has risen about 1.1 degrees Celsius since the late 1800s."
✅ Valid: "Bitcoin reached $73,000 in March 2024, marking a new all-time high."
❌ Invalid: "climate change"  # Too short (< 5 words)
❌ Invalid: "The statement is true."  # Too similar to statement
```

---

## Response Format

### Complete Response Structure

```python
VericoreSynapse(
    request_id="req-abc123",           # From validator
    statement="The claim to verify",    # From validator
    sources=["https://example.com"],   # Optional, from validator
    veridex_response=[                 # Miner's output
        SourceEvidence(
            url="https://www.example.com/article1",
            excerpt="Quote from article 1 that supports or contradicts the statement."
        ),
        SourceEvidence(
            url="https://www.example.com/article2",
            excerpt="Another quote from article 2."
        ),
        # ... up to 5 items
    ]
)
```

### Response Limits

- **Maximum items**: 5 evidence items per response (`MAX_MINER_RESPONSES = 5`)
- **Minimum items**: 0 (empty list is acceptable if no evidence found)
- **Empty response**: If no evidence is found, return `[]` (empty list)

**Note**: Validators only process the first 5 items. Any additional items are ignored.

---

## JSON Serialization

When serialized to JSON (for API responses or logging), the structure becomes:

```json
{
  "request_id": "req-abc123",
  "statement": "The Earth's temperature has increased by 1.1°C",
  "sources": [],
  "veridex_response": [
    {
      "url": "https://www.nasa.gov/climate-change",
      "excerpt": "Earth's average surface temperature has risen about 1.1 degrees Celsius since the late 1800s."
    },
    {
      "url": "https://www.ipcc.ch/report/ar6/wg1/",
      "excerpt": "Global surface temperature has increased faster since 1970 than in any other 50-year period."
    }
  ]
}
```

---

## Example Implementations

### Python Example

```python
from shared.veridex_protocol import VericoreSynapse, SourceEvidence

def veridex_forward(self, synapse: VericoreSynapse) -> VericoreSynapse:
    # Get the statement to fact-check
    statement = synapse.statement
    
    # Search for evidence (using your search API)
    search_results = self.search_for_evidence(statement)
    
    # Format evidence
    evidence = []
    for result in search_results[:5]:  # Limit to 5 items
        evidence.append(SourceEvidence(
            url=result["url"],
            excerpt=result["snippet"]
        ))
    
    # Set the response
    synapse.veridex_response = evidence
    return synapse
```

### Empty Response Example

If no evidence is found:

```python
def veridex_forward(self, synapse: VericoreSynapse) -> VericoreSynapse:
    # No evidence found
    synapse.veridex_response = []  # Empty list
    return synapse
```

---

## Validation Rules

Validators will check the following:

### URL Validation
- ✅ Must be HTTPS
- ✅ Must be accessible
- ✅ Cannot be blacklisted domain
- ✅ Cannot be search engine URL
- ✅ Domain should not be recently registered

### Excerpt Validation
- ✅ Must be at least 5 words (if provided)
- ✅ Must exist on the referenced page
- ✅ Must relate to the statement (not unrelated)
- ✅ Cannot be too similar to the original statement
- ✅ Cannot be fabricated/fake

### Response Validation
- ✅ Must be a list (can be empty)
- ✅ Maximum 5 items (additional items ignored)
- ✅ Each item must be a valid `SourceEvidence` object

---

## Error Cases

### Invalid Responses

If the miner returns an invalid response, validators will assign penalties:

| Error | Penalty | Description |
|-------|---------|-------------|
| No response | -10 | Miner fails to respond or returns `None` |
| Empty list | -5 | Miner returns `[]` (no evidence provided) |
| Invalid format | -10 | Response is malformed or corrupted |
| Non-HTTPS URL | -2 | URL doesn't use HTTPS protocol |
| Blacklisted domain | -5 | Evidence comes from blacklisted domain |
| Snippet not found | -1 | Provided snippet doesn't exist on page |
| Invalid excerpt | -5 | Snippet too short (< 5 words) or malformed |
| Search engine URL | -5 | Evidence URL is from a search engine |
| Fake snippet | -5 | Snippet is determined to be fabricated |

### Best Practices

✅ **Do:**
- Return valid HTTPS URLs
- Provide excerpts that actually exist on pages
- Limit to 5 items maximum
- Return empty list if no evidence found (better than fake evidence)
- Use authoritative sources

❌ **Don't:**
- Return non-HTTPS URLs
- Fabricate snippets
- Use search engine URLs
- Return more than 5 items
- Return snippets too similar to the statement

---

## Type Definitions

### SourceEvidence (NamedTuple)

```python
from typing import NamedTuple

class SourceEvidence(NamedTuple):
    url: str        # Required: HTTPS URL
    excerpt: str    # Optional: Text snippet (defaults to "")
```

### VericoreSynapse (Bittensor Synapse)

```python
import bittensor as bt
from typing import List, Optional

class VericoreSynapse(bt.Synapse):
    request_id: Optional[str] = None
    statement: str
    sources: List[str] = []
    veridex_response: Optional[List[SourceEvidence]] = None
```

---

## Summary

**Miner Output Schema:**
```
VericoreSynapse
  └── veridex_response: List[SourceEvidence]
       └── SourceEvidence (up to 5 items)
            ├── url: str (required, HTTPS)
            └── excerpt: str (optional, min 5 words)
```

**Key Points:**
- Return type: `VericoreSynapse` with `veridex_response` field populated
- Evidence items: List of `SourceEvidence` objects (max 5)
- Each item: `url` (required, HTTPS) + `excerpt` (optional)
- Empty list is acceptable if no evidence found
- Validators only process first 5 items

---

*Last Updated: Based on Vericore Subnet 70 implementation*
