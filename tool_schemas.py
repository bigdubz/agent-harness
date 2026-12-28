TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web when current information or live facts are needed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_source",
            "description": "Fetch a source: a web page from a complete http(s):// URL, or a local file/directory (file:// URL, absolute path, or a path relative to the working directory — directories return a listing). Never pass query-relative paths like /go/... or /url?.... Returns text from char offset up to offset + max_chars; if the output is truncated, call again with the offset it tells you to fetch more.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Full HTTP/HTTPS URL, file:// URL, or a path that exists on disk"},
                    "max_chars": {"type": "integer", "description": "Max characters to return"},
                    "offset": {"type": "integer", "description": "Character offset to start fetching from (default 0). On a truncated result, call again with offset = the value printed in the truncation notice."},
                    "raw_html": {"type": "boolean", "description": "Set true only if raw HTML tags/source code are needed; false for cleaner text."}
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_memory",
            "description": (
                "Read the AI's persistent memory file. Set list_sections=true to inspect "
                "the table of contents and available sections first; pass section to read "
                "a specific section; omit both to read the full file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "section": {
                        "type": "string",
                        "description": "Name or heading of a specific section to read."
                    },
                    "list_sections": {
                        "type": "boolean",
                        "description": "If true, return only the table of contents / available sections instead of full section contents."
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum number of characters to return."
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_memory",
            "description": (
                "Write, edit, or delete content in the AI's persistent Markdown memory file "
                "(organized under '## section_name' headings). Use action='append' to add new "
                "entries, action='replace' to update an existing 'target' snippet or the whole "
                "section body, and action='delete' to remove a 'target' snippet or an entire section."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["append", "replace", "delete", "rename"],
                        "description": "Mutation operation to perform on the memory section."
                    },
                    "section": {
                        "type": "string",
                        "description": "Name or heading of the target '## section_name' section."
                    },
                    "target": {
                        "type": "string",
                        "description": (
                            "Exact existing text to replace or delete within the section. "
                            "Omit to target the entire section body."
                        )
                    },
                    "content": {
                        "type": "string",
                        "description": "Markdown content to append or replace with. Required when action is 'append' or 'replace'. For action='rename', the new section name."
                    },
                    "create_section": {
                        "type": "boolean",
                        "description": (
                            "If true (default), create the section when missing for 'append' or 'replace'. "
                            "Set to false to fail if the section does not already exist."
                        )
                    },
                    "delete_section": {
                        "type": "boolean",
                        "description": (
                            "Set to true when action is 'delete' and 'target' is omitted to confirm "
                            "deleting the entire section."
                        )
                    }
                },
                "required": ["action", "section"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command on the user's computer and return its output.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The command to run (e.g. \"ls -la\", \"npm install\")."
                    },
                    "reason": {
                        "type": "string",
                        "description": "Why this command is being run, in plain language, so the user understands the purpose without deciphering the command itself."
                    },
                    "working_dir": {
                        "type": "string",
                        "description": "Optional directory to run the command from."
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Max seconds to wait before killing the command. Defaults to 30 if not specified."
                    }
                },
                "required": ["command", "reason"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": (
                "Create or edit a file. action='create' writes a new file (fails if it "
                "exists unless overwrite=true). action='replace' swaps an exact text "
                "snippet for new_text; errors if old_text matches 0 or >1 times "
                "(unless replace_all=true)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["create", "replace"],
                        "description": "create = new file, replace = exact snippet swap."
                    },
                    "path": {
                        "type": "string",
                        "description": "File path, relative or absolute."
                    },
                    "content": {
                        "type": "string",
                        "description": "Full file content. Required for create, ignored for replace."
                    },
                    "old_text": {
                        "type": "string",
                        "description": "Exact existing text to replace (replace only). Include surrounding lines for uniqueness."
                    },
                    "new_text": {
                        "type": "string",
                        "description": "Replacement text (replace only)."
                    },
                    "overwrite": {
                        "type": "boolean",
                        "description": "Allow create to clobber an existing file. Default false."
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace every occurrence instead of requiring exactly one. Default false."
                    }
                },
                "required": ["action", "path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "send_to",
            "description": (
                "Send a message to the user through an external service "
                "(e.g. a Discord DM). Use this to reach the user outside the "
                "current chat, e.g. to ping them when a long task finishes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {
                        "type": "string",
                        "enum": ["discord"],
                        "description": "Which service to send through. Currently only discord."
                    },
                    "message": {
                        "type": "string",
                        "description": "The message text to send."
                    }
                },
                "required": ["service", "message"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": (
                "Ask the user a question and wait for their answer. Use this to "
                "clarify ambiguity or confirm intent mid-task instead of guessing. "
                "Ask only when actually blocked on the answer, not for every small "
                "decision."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "The question to ask, phrased clearly and briefly."
                    }
                },
                "required": ["question"]
            }
        }
    }
]
