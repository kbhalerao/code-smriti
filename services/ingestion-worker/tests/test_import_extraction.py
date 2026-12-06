"""Import extraction feeds file_index.metadata.imports, which likely_cochange
resolves into an import graph. Until 2026-12-05 the JS branch missed the
`from` form, so most JS/TS/Svelte files stored no imports at all."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from v4.file_processor import FileProcessor  # noqa: E402

extract = lambda text, lang: FileProcessor.extract_imports(None, text, lang)  # noqa: E731


def test_es_module_forms():
    src = """
import { onMount } from 'svelte';
import Card from '$lib/components/Card.svelte';
import * as api from "../api";
import type { User } from './types';
import {
    a,
    b,
} from '$lib/stores/session';
export { x } from './x.js';
export * from './all';
import './side-effect.css';
const lazy = () => import('./Lazy.svelte');
const cjs = require('./legacy');
"""
    assert extract(src, "typescript") == [
        "svelte", "$lib/components/Card.svelte", "../api", "./types",
        "$lib/stores/session", "./x.js", "./all", "./side-effect.css",
        "./Lazy.svelte", "./legacy",
    ]


def test_svelte_script_block_and_dedup():
    src = """<script lang="ts">
  import Button from './Button.svelte';
  import Button2 from './Button.svelte';
  let n = 0; // important stuff from 'nowhere' is not an import
</script>
<p>import this from 'text'</p>
"""
    out = extract(src, "svelte")
    assert out[0] == "./Button.svelte"
    assert out.count("./Button.svelte") == 1


def test_python_unchanged():
    src = "from clients.models import Farm\nimport os.path\n"
    assert extract(src, "python") == ["clients.models", "os.path"]


def test_cap_is_80():
    src = "\n".join(f"import m{i} from './m{i}';" for i in range(120))
    assert len(extract(src, "javascript")) == 80
