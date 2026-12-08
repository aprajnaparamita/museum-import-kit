-- prof.lua -- per-phase timing for one imported base.
--
-- Enabled by `spawnimport_profile = true` in the conf. When off, every
-- function here is a no-op (the only cost is the enabled check inside
-- prof.tick, one boolean test per phase boundary).
--
-- Phases are timed cumulatively: prof.tick("next") closes the current
-- phase and opens the next one. The heap is sampled at every boundary, so
-- heap_peak_mb is the high-water mark of collectgarbage("count").
--
--   [prof] <base>: decode_nbt= resolve= post_blocks= vm_read= vm_fill=
--     vm_write= liquids= meta= entities= scan= solve= w_read= w_cols=
--     w_write= g_read= g_deco= g_restore= g_write= audit= gc=
--     heap_peak_mb= rss_peak_mb=
--
-- Times are milliseconds. gc= is the time spent inside every
-- collectgarbage() call made through prof.gc(). rss_peak_mb is VmHWM
-- from /proc/self/status (nil on non-Linux).

local prof = {}

local enabled = false
local active = nil
local t0 = 0
local acc = {}
local gc_us = 0
local heap_peak = 0

local PHASES = {
	"decode_nbt", "resolve", "post_blocks", "vm_read", "vm_fill", "vm_write",
	"liquids", "meta", "entities", "scan", "solve", "w_read", "w_cols",
	"w_write", "g_read", "g_deco", "g_restore", "g_write", "audit",
}

function prof.init()
	local ok, v = pcall(function()
		return core.settings:get_bool("spawnimport_profile", false)
	end)
	enabled = ok and v or false
end

-- Reset per-job accumulators. Called at the start of new_job().
function prof.reset()
	active = nil
	t0 = 0
	acc = {}
	gc_us = 0
	heap_peak = 0
end

-- Open the named phase, closing the previous one. phase == nil closes the
-- current phase without opening another (use prof.stop()).
function prof.tick(phase)
	if not enabled then return end
	local now = core.get_us_time()
	if active then
		acc[active] = (acc[active] or 0) + (now - t0)
	end
	active = phase
	t0 = now
	local h = collectgarbage("count")
	if h > heap_peak then heap_peak = h end
end

function prof.stop()
	prof.tick(nil)
end

-- Time one call into its own phase while the surrounding phase is paused
-- (e.g. palette.resolve_detailed inside the decode loop). Returns fn's
-- results unchanged.
function prof.call(phase, fn, ...)
	if not enabled then return fn(...) end
	local now = core.get_us_time()
	if active then acc[active] = (acc[active] or 0) + (now - t0) end
	local s = core.get_us_time()
	local results = { fn(...) }
	local n = #results
	local e = core.get_us_time()
	acc[phase] = (acc[phase] or 0) + (e - s)
	t0 = core.get_us_time()
	local h = collectgarbage("count")
	if h > heap_peak then heap_peak = h end
	return unpack(results, 1, n)
end

-- Drop-in replacement for collectgarbage at the hot call sites, so gc=
-- measures exactly the cost of full collections (PLAN-fast-build.md 0.3).
function prof.gc(mode)
	if not enabled then return collectgarbage(mode) end
	local t = core.get_us_time()
	local r = collectgarbage(mode)
	gc_us = gc_us + (core.get_us_time() - t)
	local h = collectgarbage("count")
	if h > heap_peak then heap_peak = h end
	return r
end

-- Approximate reachable size: count tables and string bytes reachable
-- from the given roots. Weak-keyed `seen` so the traversal itself adds
-- almost nothing to the heap. Used once per base boundary (0.3's census)
-- to name the ~3 GB block of PLAN-fast-build.md §2.5.
local function census_of(...)
	local seen = setmetatable({}, { __mode = "k" })
	local tables, bytes = 0, 0
	local function walk(v)
		if type(v) ~= "table" then return end
		if seen[v] then return end
		seen[v] = true
		tables = tables + 1
		bytes = bytes + 56 -- per-table overhead, order of magnitude
		for k, val in pairs(v) do
			if type(k) == "string" then bytes = bytes + #k + 20 end
			walk(val)
		end
	end
	for _, v in ipairs({ ... }) do walk(v) end
	return tables, bytes
end

local function rss_peak_kb()
	local f = io.open("/proc/self/status", "r")
	if not f then return nil end
	local v
	for line in f:lines() do
		if line:sub(1, 6) == "VmHWM:" then
			v = tonumber(line:match("%d+"))
			break
		end
	end
	f:close()
	return v
end

function prof.dump(job, prev_gap)
	if not enabled then return end
	prof.stop()
	local parts = {}
	local function ms(v) return string.format("%.1f", (v or 0) / 1000) end
	for _, p in ipairs(PHASES) do
		parts[#parts + 1] = p .. "=" .. ms(acc[p])
	end
	parts[#parts + 1] = "gc=" .. ms(gc_us)
	parts[#parts + 1] = string.format("heap_peak_mb=%.1f", heap_peak / 1024)
	local rss = rss_peak_kb()
	parts[#parts + 1] = "rss_peak_mb=" .. (rss and string.format("%.1f", rss / 1024) or "?")
	core.log("action", "[prof] " .. tostring(job.name) .. ": " .. table.concat(parts, " "))

	-- Heap census at the base boundary, after the line above. Names the
	-- big reachable roots: the finished job (with its reused VM buffers),
	-- the gap plan, and last_gap (the previous base's job+plan).
	local jt, jb = census_of(job)
	local pt, pb = census_of(job.gap_plan)
	local lt, lb = census_of(prev_gap)
	core.log("action", string.format(
		"[prof] %s: census job=%d tbls/%.1f MB, plan=%d tbls/%.1f MB, last_gap=%d tbls/%.1f MB",
		tostring(job.name), jt, jb / 1048576, pt, pb / 1048576, lt, lb / 1048576))
end

return prof
