-- regmerge.lua -- luajit helper for core.serialize values (PLAN-fast-build.md §3.4).
--
-- spawnimport's registry (`placed_bases`) and mcl_villages' heat map are
-- core.serialize strings ("return {...}"). core.deserialize is loadstring in
-- an empty environment, so plain luajit reads them exactly; this file writes
-- them back as a plain table constructor, which core.deserialize accepts.
--
-- usage:
--   luajit regmerge.lua take   MASTER JOB BASE OUT   -- MASTER's list + JOB's entry named BASE (replacing one of the same name)
--   luajit regmerge.lua sort   REG ORDER_JSON OUT    -- sort entries by the names' positions in ORDER_JSON (a JSON list of names)
--   luajit regmerge.lua names  REG                  -- print entry names, one per line
--   luajit regmerge.lua get    REG BASE              -- exit 0 and print 'looted=<bool>' if BASE is present, else exit 1
--   luajit regmerge.lua union  A B OUT               -- table union by key (B wins), e.g. village_poi_heatmap
-- MASTER/A may be '-' for "empty".

local function readfile(p)
	if p == "-" then return "" end
	local f = io.open(p, "rb")
	if not f then return "" end
	local s = f:read("*a")
	f:close()
	return s
end

local function deserialize(s)
	if s == nil or s == "" then return {} end
	local fn, err = loadstring(s)
	if not fn then error("cannot parse: " .. tostring(err)) end
	setfenv(fn, {})
	local ok, v = pcall(fn)
	if not ok then error("cannot evaluate: " .. tostring(v)) end
	return v or {}
end

local keywords = {}
for w in ([[and break do else elseif end false for function goto if in local nil not or repeat return then true until while]]):gmatch("%S+") do
	keywords[w] = true
end

local function ser(v, out)
	local t = type(v)
	if t == "number" then
		if v ~= v then out[#out + 1] = "0/0"
		elseif v == math.huge then out[#out + 1] = "1/0"
		elseif v == -math.huge then out[#out + 1] = "-1/0"
		elseif v == math.floor(v) and math.abs(v) < 2 ^ 53 then out[#out + 1] = string.format("%d", v)
		else out[#out + 1] = string.format("%.17g", v) end
	elseif t == "string" then
		out[#out + 1] = string.format("%q", v)
	elseif t == "boolean" then
		out[#out + 1] = v and "true" or "false"
	elseif t == "table" then
		out[#out + 1] = "{"
		local n = #v
		for i = 1, n do
			ser(v[i], out)
			out[#out + 1] = ", "
		end
		local keys = {}
		for k in pairs(v) do
			if not (type(k) == "number" and k >= 1 and k <= n and k == math.floor(k)) then
				keys[#keys + 1] = k
			end
		end
		table.sort(keys, function(a, b)
			if type(a) == type(b) then return a < b end
			return type(a) < type(b)
		end)
		for _, k in ipairs(keys) do
			if type(k) == "string" and k:match("^[%a_][%w_]*$") and not keywords[k] then
				out[#out + 1] = k
			else
				out[#out + 1] = "["
				ser(k, out)
				out[#out + 1] = "]"
			end
			out[#out + 1] = " = "
			ser(v[k], out)
			out[#out + 1] = ", "
		end
		out[#out + 1] = "}"
	elseif t == "nil" then
		out[#out + 1] = "nil"
	else
		error("cannot serialize a " .. t)
	end
end

local function serialize(v)
	local out = { "return " }
	ser(v, out)
	return table.concat(out)
end

local function writefile(p, s)
	local f = assert(io.open(p, "wb"))
	f:write(s)
	f:close()
end

local cmd = arg[1]
if cmd == "take" then
	local master = deserialize(readfile(arg[2]))
	local job = deserialize(readfile(arg[3]))
	local base = arg[4]
	local entry
	for _, e in ipairs(job) do
		if e.name == base then entry = e end
	end
	if not entry then
		io.stderr:write("regmerge: no entry named " .. base .. " in the job registry\n")
		os.exit(2)
	end
	local out, replaced = {}, false
	for _, e in ipairs(master) do
		if e.name == base then
			out[#out + 1] = entry
			replaced = true
		else
			out[#out + 1] = e
		end
	end
	if not replaced then out[#out + 1] = entry end
	writefile(arg[5], serialize(out))
	print(string.format("entries=%d looted=%s", #out, tostring(entry.looted == true)))
elseif cmd == "sort" then
	local reg = deserialize(readfile(arg[2]))
	local names = readfile(arg[3])
	-- minimal JSON string-list scanner (\" and \\ escapes; names are ASCII)
	local pos, i, k = {}, 0, 1
	while true do
		local s = names:find('"', k, true)
		if not s then break end
		local buf, j = {}, s + 1
		while j <= #names do
			local c = names:sub(j, j)
			if c == "\\" then
				buf[#buf + 1] = names:sub(j + 1, j + 1)
				j = j + 2
			elseif c == '"' then
				break
			else
				buf[#buf + 1] = c
				j = j + 1
			end
		end
		i = i + 1
		local nm = table.concat(buf)
		if not pos[nm] then pos[nm] = i end
		k = j + 1
	end
	table.sort(reg, function(a, b)
		return (pos[a.name] or 1e9) < (pos[b.name] or 1e9)
	end)
	writefile(arg[4], serialize(reg))
	print(string.format("entries=%d", #reg))
elseif cmd == "names" then
	for _, e in ipairs(deserialize(readfile(arg[2]))) do print(e.name) end
elseif cmd == "get" then
	for _, e in ipairs(deserialize(readfile(arg[2]))) do
		if e.name == arg[3] then
			print("looted=" .. tostring(e.looted == true))
			os.exit(0)
		end
	end
	os.exit(1)
elseif cmd == "union" then
	local a = deserialize(readfile(arg[2]))
	local b = deserialize(readfile(arg[3]))
	for k, v in pairs(b) do a[k] = v end
	writefile(arg[4], serialize(a))
else
	io.stderr:write("usage: see the header of regmerge.lua\n")
	os.exit(1)
end
