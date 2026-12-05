// Read-only Ghidra headless postScript for Tare offline recon (RCN-01 / RCN-03).
// Native Java GhidraScript: works across Ghidra 10, 11, and 12+ with zero Jython or PyGhidra dependency.
// Performs strictly read-only inspection of currentProgram and writes deterministic paginated JSON
// bound to target_sha256 and plan_nonce.
// @category TareRecon

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;

import ghidra.app.util.headless.HeadlessScript;
import ghidra.framework.Application;
import ghidra.program.model.address.Address;
import ghidra.program.model.address.AddressIterator;
import ghidra.program.model.address.AddressSetView;
import ghidra.program.model.lang.Language;
import ghidra.program.model.listing.Data;
import ghidra.program.model.listing.DataIterator;
import ghidra.program.model.listing.Function;
import ghidra.program.model.listing.FunctionIterator;
import ghidra.program.model.listing.FunctionManager;
import ghidra.program.model.mem.MemoryBlock;
import ghidra.program.model.symbol.Namespace;
import ghidra.program.model.symbol.ReferenceIterator;
import ghidra.program.model.symbol.ReferenceManager;
import ghidra.program.model.symbol.Symbol;
import ghidra.program.model.symbol.SymbolIterator;
import ghidra.program.model.symbol.SymbolTable;

public class TareReconExport extends HeadlessScript {

    private static final Set<String> ALLOWED_OPS = new HashSet<>(Arrays.asList(
        "inventory", "sections", "imports_exports", "strings", "symbols", "functions"
    ));
    private static final int MAX_PAGE_LIMIT = 100;
    private static final int MAX_IMPORTS_PER_LIB = 256;
    private static final int MAX_FUNCTIONS_SCAN = 4096;
    private static final int MAX_SYMBOLS_SCAN = 4096;
    private static final int MAX_STRINGS_SCAN = 4096;

    @Override
    protected void run() throws Exception {
        String[] args = getScriptArgs();
        if (args == null || args.length < 2) {
            throw new IllegalArgumentException("Expected <query_plan.json> <output.json> arguments.");
        }
        String planPath = args[0];
        String outPath = args[1];
        String rawPlan = new String(Files.readAllBytes(Paths.get(planPath)), StandardCharsets.UTF_8);
        @SuppressWarnings("unchecked")
        Map<String, Object> plan = (Map<String, Object>) new MiniJsonParser(rawPlan).parse();

        List<String> ops = new ArrayList<>();
        Object rawQueries = plan.get("queries");
        if (rawQueries instanceof List<?>) {
            for (Object item : (List<?>) rawQueries) {
                if (item instanceof String && ALLOWED_OPS.contains(item) && !ops.contains(item)) {
                    ops.add((String) item);
                }
            }
        }
        int offset = Math.max(0, asInt(plan.get("offset"), 0));
        int limit = Math.min(Math.max(1, asInt(plan.get("limit"), 50)), MAX_PAGE_LIMIT);
        int minLen = Math.max(3, asInt(plan.get("min_len"), 4));
        String substring = plan.get("substring") instanceof String ? (String) plan.get("substring") : null;

        Map<String, Object> results = new TreeMap<>();
        List<String> unknowns = new ArrayList<>();

        for (String op : ops) {
            switch (op) {
                case "inventory":
                    results.put(op, extractInventory());
                    break;
                case "sections":
                    results.put(op, extractSections(offset, limit));
                    break;
                case "imports_exports": {
                    Map<String, Object> res = extractImportsExports(offset, limit);
                    @SuppressWarnings("unchecked")
                    List<String> tlibs = (List<String>) res.get("truncated_import_libraries");
                    if (tlibs != null) {
                        for (String lib : tlibs) {
                            unknowns.add(String.format(
                                "Ghidra imports list truncated at %d symbols for library %s.",
                                MAX_IMPORTS_PER_LIB, lib
                            ));
                        }
                    }
                    if (Boolean.TRUE.equals(res.get("exports_truncated"))) {
                        unknowns.add(String.format(
                            "Ghidra exports list truncated at cap (%d).", MAX_SYMBOLS_SCAN
                        ));
                    }
                    results.put(op, res);
                    break;
                }
                case "symbols": {
                    Map<String, Object> res = extractSymbols(offset, limit);
                    if (Boolean.TRUE.equals(res.get("truncated"))) {
                        unknowns.add(String.format(
                            "Ghidra symbols output truncated at cap (%d).", MAX_SYMBOLS_SCAN
                        ));
                    }
                    results.put(op, res);
                    break;
                }
                case "strings": {
                    Map<String, Object> res = extractStrings(offset, limit, minLen, substring);
                    if (Boolean.TRUE.equals(res.get("truncated"))) {
                        unknowns.add(String.format(
                            "Ghidra defined strings truncated at cap (%d).", MAX_STRINGS_SCAN
                        ));
                    }
                    results.put(op, res);
                    break;
                }
                case "functions": {
                    Map<String, Object> res = extractFunctions(offset, limit);
                    if (Boolean.TRUE.equals(res.get("truncated"))) {
                        unknowns.add(String.format(
                            "Ghidra function inventory truncated at cap (%d).", MAX_FUNCTIONS_SCAN
                        ));
                    }
                    results.put(op, res);
                    break;
                }
                default:
                    break;
            }
        }

        String ghidraVer = "unknown";
        try {
            String ver = Application.getApplicationVersion();
            if (ver != null && !ver.isEmpty()) {
                ghidraVer = ver;
            }
        } catch (Throwable ignored) {
            // Keep "unknown".
        }

        boolean analysisTimedOut = false;
        try {
            analysisTimedOut = analysisTimeoutOccurred();
        } catch (Throwable ignored) {
            analysisTimedOut = false;
        }
        if (analysisTimedOut) {
            unknowns.add(
                "Ghidra auto-analysis timed out (-analysisTimeoutPerFile); recovered functions/strings/symbols may be incomplete."
            );
        }

        Map<String, Object> payload = new TreeMap<>();
        payload.put("schema", "tare.tools/ghidra-recon-export/1");
        payload.put("backend", "ghidra-headless");
        payload.put("ghidra_version", ghidraVer);
        payload.put("analysis_timed_out", Boolean.valueOf(analysisTimedOut));
        payload.put("target_sha256", plan.get("target_sha256"));
        payload.put("plan_nonce", plan.get("plan_nonce"));
        payload.put("read_only", Boolean.TRUE);
        payload.put("results", results);
        payload.put("unknowns", unknowns);

        StringBuilder sb = new StringBuilder(4096);
        writeJsonValue(sb, payload, 0);
        sb.append('\n');
        Files.write(Paths.get(outPath), sb.toString().getBytes(StandardCharsets.UTF_8));
    }

    private Map<String, Object> extractInventory() {
        Language lang = currentProgram.getLanguage();
        MemoryBlock[] blocks = currentProgram.getMemory().getBlocks();
        FunctionManager fm = currentProgram.getFunctionManager();
        SymbolTable st = currentProgram.getSymbolTable();
        long ep = 0L;
        try {
            AddressIterator epIter = st.getExternalEntryPointIterator();
            if (epIter.hasNext()) {
                ep = epIter.next().getOffset();
            }
        } catch (Throwable ignored) {
            ep = 0L;
        }
        String fmt = currentProgram.getExecutableFormat();
        Map<String, Object> out = new TreeMap<>();
        out.put("format", (fmt != null && !fmt.isEmpty()) ? fmt : "UNKNOWN");
        out.put("architecture", String.valueOf(lang.getProcessor()));
        out.put("endianness", lang.isBigEndian() ? "big" : "little");
        out.put("entry_point", ep);
        out.put("section_count", blocks.length);
        out.put("function_count", fm.getFunctionCount());
        out.put("language_id", String.valueOf(lang.getLanguageID()));
        out.put("compiler_spec", String.valueOf(currentProgram.getCompilerSpec().getCompilerSpecID()));
        return out;
    }

    private Map<String, Object> extractSections(int offset, int limit) {
        MemoryBlock[] blocks = currentProgram.getMemory().getBlocks();
        List<Map<String, Object>> items = new ArrayList<>(blocks.length);
        for (int idx = 0; idx < blocks.length; idx++) {
            MemoryBlock blk = blocks[idx];
            StringBuilder perms = new StringBuilder(3);
            if (blk.isRead()) perms.append('R');
            if (blk.isWrite()) perms.append('W');
            if (blk.isExecute()) perms.append('X');
            Map<String, Object> row = new TreeMap<>();
            row.put("index", idx);
            row.put("name", blk.getName());
            row.put("virtual_address", blk.getStart().getOffset());
            row.put("virtual_size", blk.getSize());
            row.put("permissions", perms.length() > 0 ? perms.toString() : "-");
            row.put("initialized", blk.isInitialized());
            items.add(row);
        }
        Map<String, Object> out = new TreeMap<>();
        out.put("total", items.size());
        out.put("offset", offset);
        out.put("limit", limit);
        out.put("next_offset", (offset + limit < items.size()) ? (offset + limit) : null);
        out.put("items", slice(items, offset, limit));
        return out;
    }

    private Map<String, Object> extractImportsExports(int offset, int limit) {
        SymbolTable st = currentProgram.getSymbolTable();
        Map<String, List<String>> byLib = new TreeMap<>();
        Map<String, Integer> countsByLib = new HashMap<>();
        Set<String> truncatedLibs = new HashSet<>();

        SymbolIterator extIter = st.getExternalSymbols();
        while (extIter.hasNext()) {
            Symbol sym = extIter.next();
            Namespace parent = sym.getParentNamespace();
            String lib = parent != null ? parent.getName() : "EXTERNAL";
            int count = countsByLib.getOrDefault(lib, 0) + 1;
            countsByLib.put(lib, count);
            List<String> funcs = byLib.computeIfAbsent(lib, k -> new ArrayList<>());
            if (funcs.size() < MAX_IMPORTS_PER_LIB) {
                funcs.add(sym.getName());
            } else {
                truncatedLibs.add(lib);
            }
        }

        List<Map<String, Object>> imports = new ArrayList<>(byLib.size());
        for (Map.Entry<String, List<String>> entry : byLib.entrySet()) {
            String lib = entry.getKey();
            List<String> funcs = entry.getValue();
            int totalForLib = countsByLib.getOrDefault(lib, funcs.size());
            Map<String, Object> row = new TreeMap<>();
            row.put("library", lib);
            row.put("functions", funcs);
            row.put("function_count", totalForLib);
            row.put("truncated", totalForLib > funcs.size());
            imports.add(row);
        }

        List<Map<String, Object>> exports = new ArrayList<>();
        boolean exportsTruncated = false;
        AddressIterator epIter = st.getExternalEntryPointIterator();
        while (epIter.hasNext()) {
            Address addr = epIter.next();
            if (exports.size() >= MAX_SYMBOLS_SCAN) {
                exportsTruncated = true;
                break;
            }
            Symbol sym = st.getPrimarySymbol(addr);
            if (sym != null) {
                Map<String, Object> row = new TreeMap<>();
                row.put("name", sym.getName());
                row.put("rva", addr.getOffset());
                exports.add(row);
            }
        }

        List<String> sortedTruncLibs = new ArrayList<>(truncatedLibs);
        Collections.sort(sortedTruncLibs);

        Map<String, Object> out = new TreeMap<>();
        out.put("imports_total", imports.size());
        out.put("exports_total", exports.size());
        out.put("truncated_import_libraries", sortedTruncLibs);
        out.put("exports_truncated", exportsTruncated);
        out.put("offset", offset);
        out.put("limit", limit);
        out.put("imports_next_offset", (offset + limit < imports.size()) ? (offset + limit) : null);
        out.put("exports_next_offset", (offset + limit < exports.size()) ? (offset + limit) : null);
        out.put("imports", slice(imports, offset, limit));
        out.put("exports", slice(exports, offset, limit));
        return out;
    }

    private Map<String, Object> extractSymbols(int offset, int limit) {
        SymbolTable st = currentProgram.getSymbolTable();
        List<Map<String, Object>> items = new ArrayList<>();
        boolean truncated = false;
        SymbolIterator it = st.getAllSymbols(true);
        while (it.hasNext()) {
            Symbol sym = it.next();
            if (items.size() >= MAX_SYMBOLS_SCAN) {
                truncated = true;
                break;
            }
            Map<String, Object> row = new TreeMap<>();
            row.put("name", sym.getName());
            row.put("value", sym.getAddress().getOffset());
            row.put("symbol_type", String.valueOf(sym.getSymbolType()));
            row.put("external", sym.isExternal());
            items.add(row);
        }
        Map<String, Object> out = new TreeMap<>();
        out.put("total", items.size());
        out.put("truncated", truncated);
        out.put("offset", offset);
        out.put("limit", limit);
        out.put("next_offset", (offset + limit < items.size()) ? (offset + limit) : null);
        out.put("items", slice(items, offset, limit));
        return out;
    }

    private Map<String, Object> extractStrings(int offset, int limit, int minLen, String substring) {
        DataIterator it = currentProgram.getListing().getDefinedData(true);
        String needle = (substring != null && !substring.isEmpty())
            ? substring.toLowerCase(Locale.ROOT)
            : null;
        List<Map<String, Object>> items = new ArrayList<>();
        boolean truncated = false;
        while (it.hasNext()) {
            Data data = it.next();
            if (!data.hasStringValue()) {
                continue;
            }
            String val = data.getDefaultValueRepresentation();
            if (val == null) {
                val = "";
            }
            if (val.length() < minLen) {
                continue;
            }
            if (needle != null && !val.toLowerCase(Locale.ROOT).contains(needle)) {
                continue;
            }
            if (items.size() >= MAX_STRINGS_SCAN) {
                truncated = true;
                break;
            }
            boolean valTrunc = val.length() > 256;
            Map<String, Object> row = new TreeMap<>();
            row.put("address", data.getAddress().getOffset());
            row.put("byte_len", data.getLength());
            row.put("value", valTrunc ? val.substring(0, 256) : val);
            row.put("value_truncated", valTrunc);
            items.add(row);
        }
        Map<String, Object> out = new TreeMap<>();
        out.put("total_matched", items.size());
        out.put("truncated", truncated);
        out.put("offset", offset);
        out.put("limit", limit);
        out.put("next_offset", (offset + limit < items.size()) ? (offset + limit) : null);
        out.put("items", slice(items, offset, limit));
        return out;
    }

    private Map<String, Object> extractFunctions(int offset, int limit) {
        FunctionManager fm = currentProgram.getFunctionManager();
        ReferenceManager rm = currentProgram.getReferenceManager();
        List<Map<String, Object>> items = new ArrayList<>();
        boolean truncated = false;
        FunctionIterator it = fm.getFunctions(true);
        while (it.hasNext()) {
            Function fn = it.next();
            if (items.size() >= MAX_FUNCTIONS_SCAN) {
                truncated = true;
                break;
            }
            Address entry = fn.getEntryPoint();
            AddressSetView body = fn.getBody();
            int xrefCount = 0;
            try {
                ReferenceIterator refIt = rm.getReferencesTo(entry);
                while (refIt.hasNext() && xrefCount < 1000) {
                    refIt.next();
                    xrefCount++;
                }
            } catch (Throwable ignored) {
                xrefCount = 0;
            }
            String cc = fn.getCallingConventionName();
            Map<String, Object> row = new TreeMap<>();
            row.put("name", fn.getName());
            row.put("entry_address", entry.getOffset());
            row.put("body_size_bytes", body != null ? body.getNumAddresses() : 0L);
            row.put("calling_convention", (cc != null && !cc.isEmpty()) ? cc : "unknown");
            row.put("is_thunk", fn.isThunk());
            row.put("is_external", fn.isExternal());
            row.put("xref_to_count", xrefCount);
            items.add(row);
        }
        Map<String, Object> out = new TreeMap<>();
        out.put("total", items.size());
        out.put("truncated", truncated);
        out.put("offset", offset);
        out.put("limit", limit);
        out.put("next_offset", (offset + limit < items.size()) ? (offset + limit) : null);
        out.put("items", slice(items, offset, limit));
        return out;
    }

    private static <T> List<T> slice(List<T> list, int offset, int limit) {
        if (offset >= list.size()) {
            return Collections.emptyList();
        }
        return new ArrayList<>(list.subList(offset, Math.min(list.size(), offset + limit)));
    }

    private static int asInt(Object value, int fallback) {
        if (value instanceof Number) {
            return ((Number) value).intValue();
        }
        return fallback;
    }

    // Minimal zero-dependency JSON writer (deterministic sorted keys).
    private static void writeJsonValue(StringBuilder sb, Object val, int indent) {
        if (val == null) {
            sb.append("null");
        } else if (val instanceof Boolean) {
            sb.append(((Boolean) val) ? "true" : "false");
        } else if (val instanceof Number) {
            sb.append(val.toString());
        } else if (val instanceof String) {
            writeJsonString(sb, (String) val);
        } else if (val instanceof Map<?, ?>) {
            Map<?, ?> map = (Map<?, ?>) val;
            if (map.isEmpty()) {
                sb.append("{}");
                return;
            }
            sb.append("{\n");
            boolean first = true;
            for (Map.Entry<?, ?> entry : map.entrySet()) {
                if (!first) sb.append(",\n");
                first = false;
                writeIndent(sb, indent + 2);
                writeJsonString(sb, String.valueOf(entry.getKey()));
                sb.append(": ");
                writeJsonValue(sb, entry.getValue(), indent + 2);
            }
            sb.append('\n');
            writeIndent(sb, indent);
            sb.append('}');
        } else if (val instanceof List<?>) {
            List<?> list = (List<?>) val;
            if (list.isEmpty()) {
                sb.append("[]");
                return;
            }
            sb.append("[\n");
            for (int i = 0; i < list.size(); i++) {
                if (i > 0) sb.append(",\n");
                writeIndent(sb, indent + 2);
                writeJsonValue(sb, list.get(i), indent + 2);
            }
            sb.append('\n');
            writeIndent(sb, indent);
            sb.append(']');
        } else {
            writeJsonString(sb, String.valueOf(val));
        }
    }

    private static void writeIndent(StringBuilder sb, int count) {
        for (int i = 0; i < count; i++) sb.append(' ');
    }

    private static void writeJsonString(StringBuilder sb, String s) {
        sb.append('"');
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\b': sb.append("\\b"); break;
                case '\f': sb.append("\\f"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
            }
        }
        sb.append('"');
    }

    // Minimal zero-dependency JSON parser for the host-compiled query_plan.json.
    private static final class MiniJsonParser {
        private final String src;
        private int pos;

        MiniJsonParser(String src) {
            this.src = src;
        }

        Object parse() {
            skipWs();
            Object v = parseValue();
            skipWs();
            return v;
        }

        private void skipWs() {
            while (pos < src.length()) {
                char c = src.charAt(pos);
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') pos++;
                else break;
            }
        }

        private Object parseValue() {
            skipWs();
            if (pos >= src.length()) throw new IllegalArgumentException("Unexpected end of JSON");
            char c = src.charAt(pos);
            if (c == '{') return parseObject();
            if (c == '[') return parseArray();
            if (c == '"') return parseString();
            if (c == 't' && src.startsWith("true", pos)) { pos += 4; return Boolean.TRUE; }
            if (c == 'f' && src.startsWith("false", pos)) { pos += 5; return Boolean.FALSE; }
            if (c == 'n' && src.startsWith("null", pos)) { pos += 4; return null; }
            if (c == '-' || (c >= '0' && c <= '9')) return parseNumber();
            throw new IllegalArgumentException("Unexpected JSON char at " + pos + ": " + c);
        }

        private Map<String, Object> parseObject() {
            pos++; // '{'
            Map<String, Object> map = new LinkedHashMap<>();
            skipWs();
            if (pos < src.length() && src.charAt(pos) == '}') { pos++; return map; }
            while (true) {
                skipWs();
                String key = parseString();
                skipWs();
                if (pos >= src.length() || src.charAt(pos) != ':') {
                    throw new IllegalArgumentException("Expected ':' at " + pos);
                }
                pos++;
                Object val = parseValue();
                map.put(key, val);
                skipWs();
                if (pos < src.length() && src.charAt(pos) == ',') { pos++; continue; }
                if (pos < src.length() && src.charAt(pos) == '}') { pos++; return map; }
                throw new IllegalArgumentException("Expected ',' or '}' at " + pos);
            }
        }

        private List<Object> parseArray() {
            pos++; // '['
            List<Object> list = new ArrayList<>();
            skipWs();
            if (pos < src.length() && src.charAt(pos) == ']') { pos++; return list; }
            while (true) {
                list.add(parseValue());
                skipWs();
                if (pos < src.length() && src.charAt(pos) == ',') { pos++; continue; }
                if (pos < src.length() && src.charAt(pos) == ']') { pos++; return list; }
                throw new IllegalArgumentException("Expected ',' or ']' at " + pos);
            }
        }

        private String parseString() {
            if (pos >= src.length() || src.charAt(pos) != '"') {
                throw new IllegalArgumentException("Expected '\"' at " + pos);
            }
            pos++;
            StringBuilder sb = new StringBuilder();
            while (pos < src.length()) {
                char c = src.charAt(pos++);
                if (c == '"') return sb.toString();
                if (c == '\\') {
                    if (pos >= src.length()) throw new IllegalArgumentException("Truncated escape");
                    char e = src.charAt(pos++);
                    switch (e) {
                        case '"': sb.append('"'); break;
                        case '\\': sb.append('\\'); break;
                        case '/': sb.append('/'); break;
                        case 'b': sb.append('\b'); break;
                        case 'f': sb.append('\f'); break;
                        case 'n': sb.append('\n'); break;
                        case 'r': sb.append('\r'); break;
                        case 't': sb.append('\t'); break;
                        case 'u':
                            String hex = src.substring(pos, pos + 4);
                            sb.append((char) Integer.parseInt(hex, 16));
                            pos += 4;
                            break;
                        default:
                            throw new IllegalArgumentException("Invalid escape: \\" + e);
                    }
                } else {
                    sb.append(c);
                }
            }
            throw new IllegalArgumentException("Unterminated string");
        }

        private Number parseNumber() {
            int start = pos;
            if (src.charAt(pos) == '-') pos++;
            while (pos < src.length() && Character.isDigit(src.charAt(pos))) pos++;
            boolean isFloat = false;
            if (pos < src.length() && src.charAt(pos) == '.') {
                isFloat = true;
                pos++;
                while (pos < src.length() && Character.isDigit(src.charAt(pos))) pos++;
            }
            if (pos < src.length() && (src.charAt(pos) == 'e' || src.charAt(pos) == 'E')) {
                isFloat = true;
                pos++;
                if (pos < src.length() && (src.charAt(pos) == '+' || src.charAt(pos) == '-')) pos++;
                while (pos < src.length() && Character.isDigit(src.charAt(pos))) pos++;
            }
            String tok = src.substring(start, pos);
            return isFloat ? Double.valueOf(tok) : Long.valueOf(tok);
        }
    }
}
