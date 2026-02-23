PROFILES: dict[str, dict] = {
    "read-only": {
        "allowed_tools": ["Read", "LS", "Grep", "Glob"],
        "permission_mode": "default",
        "description": "Read files only, no execution",
    },
    "dev": {
        "allowed_tools": ["Read", "Write", "Edit", "Bash", "LS", "Grep", "Glob"],
        "permission_mode": "acceptEdits",
        "description": "Full development access",
    },
    "ops": {
        "allowed_tools": ["Read", "Write", "Edit", "Bash", "LS", "Grep", "Glob", "WebFetch"],
        "permission_mode": "acceptEdits",
        "description": "Dev plus web access",
    },
    "sandbox": {
        "allowed_tools": ["Read", "Write", "Edit", "Bash"],
        "permission_mode": "acceptEdits",
        "description": "Isolated execution, no web or search",
    },
}


def resolve_profile(name: str) -> dict:
    return PROFILES.get(name, PROFILES["dev"])
