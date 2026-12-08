-- admintest: checks for museumadmin, museumaccess and museumwarp on Mineclonia,
-- with stand-in player objects (no client needed). Run by tools/admintest/run.sh.
local fails = 0
local function ok(c, msg)
	if not c then fails = fails + 1 end
	core.log("action", "[admintest] " .. (c and "PASS " or "FAIL ") .. msg)
end

local fakes = {}
local function fake_player(name, pos)
	local store, props, children = {}, {
		is_visible = true, pointable = true, makes_footstep_sound = true, show_on_minimap = true,
		nametag_color = { a = 225, r = 225, g = 225, b = 225 },
	}, {}
	local hp, p = 20, vector.copy(pos)
	local meta = {
		get_string = function(_, k) return store[k] or "" end,
		set_string = function(_, k, v) store[k] = v ~= "" and v or nil end,
		get = function(_, k) return store[k] end,
		get_float = function(_, k) return tonumber(store[k]) or 0 end,
		set_float = function(_, k, v) store[k] = tostring(v) end,
		get_int = function(_, k) return math.floor(tonumber(store[k]) or 0) end,
		set_int = function(_, k, v) store[k] = tostring(v) end,
		contains = function(_, k) return store[k] ~= nil end,
	}
	setmetatable(meta, { __index = function() return function() end end })
	local obj = {
		_props = props, _children = children,
		get_player_name = function() return name end,
		is_player = function() return true end,
		get_meta = function() return meta end,
		get_properties = function() return table.copy(props) end,
		set_properties = function(_, t) for k, v in pairs(t) do props[k] = v end end,
		get_children = function() return children end,
		get_pos = function() return vector.copy(p) end,
		set_pos = function(_, np) p = vector.copy(np) end,
		get_hp = function() return hp end,
		set_hp = function(_, h) hp = h end,
		set_detach = function() end,
	}
	setmetatable(obj, { __index = function() return function() end end })
	store["mcl_health"] = "20"
	fakes[name] = obj
	return obj
end
local function fake_child(visible, wieldview)
	local props = { is_visible = visible }
	local ent = wieldview and { name = "mcl_wieldview:wieldview", _item = "mcl_tools:sword_diamond" } or nil
	return { _props = props, get_properties = function() return table.copy(props) end,
		set_properties = function(_, t) for k, v in pairs(t) do props[k] = v end end,
		get_luaentity = function() return ent end, _ent = ent }
end

local orig_gpbn = core.get_player_by_name
core.get_player_by_name = function(n) return fakes[n] or orig_gpbn(n) end

-- Only the museum mods' join hooks: Mineclonia's would register the fake
-- players in its own per-player globalsteps.
local MUSEUM = { museumaccess = true, museumwarp = true, museumadmin = true }
local function fakejoin(p)
	for _, f in ipairs(core.registered_on_joinplayers) do
		local origin = core.callback_origins[f]
		if origin and MUSEUM[origin.mod] then
			local good, err = pcall(f, p, nil)
			if not good then core.log("action", "[admintest] join hook error: " .. tostring(err)) end
		end
	end
end
local function fields(p, form, f)
	for _, h in ipairs(core.registered_on_player_receive_fields) do
		local good, r = pcall(h, p, form, f)
		if not good then core.log("action", "[admintest] handler error: " .. tostring(r)) end
		if good and r then return end
	end
end

core.after(2, function()
	local auth = core.get_auth_handler()
	for _, n in ipairs({ "dara", "visitor" }) do
		if not auth.get_auth(n) then auth.create_auth(n, core.get_password_hash(n, "x")) end
	end
	local dara = fake_player("dara", { x = 0, y = 12, z = 0 })
	local visitor = fake_player("visitor", { x = 500, y = 30, z = -200 })
	local sword, misc = fake_child(true, true), fake_child(true, false)
	table.insert(dara._children, sword); table.insert(dara._children, misc)

	-- commands and privileges
	ok(core.registered_chatcommands.players and core.registered_chatcommands.players.privs.server, "/players needs server")
	ok(core.registered_chatcommands.spectator and core.registered_chatcommands.spectator.privs.server, "/spectator needs server")
	fakejoin(dara); fakejoin(visitor)
	local vp = core.get_player_privs("visitor")
	ok(vp.interact and vp.shout, "visitor has interact, shout")
	local extra = {}
	for priv in pairs(vp) do if priv ~= "interact" and priv ~= "shout" then extra[#extra + 1] = priv end end
	ok(#extra == 0, "visitor has nothing else after join (extra: " .. table.concat(extra, ",") .. ")")
	ok(core.check_player_privs("dara", { server = true, ban = true, warp = true, fly = true, noclip = true }), "dara is admin")
	ok(not core.is_creative_enabled(""), "world is not creative")

	-- Mineclonia's gamemode-change hooks (hand mesh, inventory) need a real
	-- player; set_gamemode itself still writes the gamemode.
	mcl_gamemode.registered_on_gamemode_change = {}
	local not_admin = {}
	for priv, def in pairs(core.registered_privileges) do
		if not def.give_to_admin then not_admin[#not_admin + 1] = priv end
	end
	core.log("action", "[admintest] privs without give_to_admin: " .. table.concat(not_admin, ","))

	-- spectator on
	local good, err = pcall(museumadmin.set_spectating, dara, true)
	ok(good, "spectator on runs (" .. tostring(err) .. ")")
	local pr = dara._props
	ok(pr.is_visible == false and pr.pointable == false and pr.makes_footstep_sound == false
		and pr.show_on_minimap == false and pr.nametag_color.a == 0, "spectator hides model, nametag, minimap, footsteps")
	ok(sword._props.is_visible == false and misc._props.is_visible == false, "held item and other attachments hidden")
	ok(dara:get_meta():get_string("gamemode") == "creative", "spectator switches dara to creative (mobs ignore)")
	ok(museumadmin.is_spectating(dara), "is_spectating")

	-- join/leave messages and /status
	local sent = {}
	local orig_all = core.chat_send_all
	core.chat_send_all = function(m) sent[#sent + 1] = m end
	core.send_join_message("dara"); core.send_leave_message("dara", false)
	ok(#sent == 0, "no join/leave message for a spectator")
	core.send_join_message("visitor")
	ok(#sent == 1, "visitor's join message still sent")
	core.chat_send_all = orig_all
	local s = museumadmin._strip_spectators(
		"# Server: version: 5.17.0 | game: Mineclonia | uptime: 1m | max lag: 0.1s | clients: alice, dara, visitor\n# Server: hi")
	ok(s:find("clients: alice, visitor\n", 1, true) ~= nil, "/status hides spectator: " .. s:gsub("\n", " / "))
	ok(type(core.get_server_status("visitor", false)) == "string", "get_server_status still works")

	-- the /players window
	local orig_gcp = core.get_connected_players
	core.get_connected_players = function() return { dara, visitor } end
	local fs = museumadmin._panel_formspec("dara")
	ok(fs:find("textlist%[[^%]]*;players;visitor;0;false%]") ~= nil, "window lists visitor, not dara")
	ok(fs:find("Leave spectator mode", 1, true) ~= nil, "window shows spectator toggle")
	fields(dara, "museumadmin:players", { players = "CHG:1" })
	fs = museumadmin._panel_formspec("dara")
	ok(fs:find("Position: 500\\, 30\\, -200", 1, true) ~= nil, "selecting shows visitor's position")
	fields(dara, "museumadmin:players", { teleport = "x" })
	ok(vector.equals(dara:get_pos(), visitor:get_pos()), "teleport moves dara to visitor")
	fields(dara, "museumadmin:players", { kill = "x" })
	ok(visitor:get_hp() == 0, "kill sets visitor HP to 0 (hp=" .. visitor:get_hp() .. ")")
	local banned, kicked
	local ob, ok_ = core.ban_player, core.kick_player
	core.ban_player = function(n) banned = n; return true end
	core.kick_player = function(n) kicked = n; return true end
	fields(dara, "museumadmin:players", { ban = "x" })
	ok(banned == nil, "ban asks first")
	fields(dara, "museumadmin:ban", { confirm = "x" })
	ok(banned == "visitor" and kicked == "visitor", "confirm bans and kicks visitor")
	core.ban_player, core.kick_player = ob, ok_
	fields(visitor, "museumadmin:players", { kill = "x" })
	core.get_connected_players = orig_gcp

	-- spectator off
	good, err = pcall(museumadmin.set_spectating, dara, false)
	ok(good, "spectator off runs (" .. tostring(err) .. ")")
	ok(pr.is_visible == true and pr.pointable == true and pr.makes_footstep_sound == true
		and pr.show_on_minimap == true and pr.nametag_color.a == 225, "spectator off restores properties")
	ok(misc._props.is_visible == true and sword._ent._item == nil, "attachments restored (wieldview refreshes)")
	ok(dara:get_meta():get_string("gamemode") == "survival", "gamemode restored to survival")
	ok(not museumadmin.is_spectating(dara), "not spectating")

	-- /seed is admin-only
	local seedcmd = core.registered_chatcommands["seed"]
	ok(seedcmd ~= nil and seedcmd.privs and seedcmd.privs.server == true, "/seed needs the server privilege")
	ok(not core.check_player_privs("visitor", seedcmd and seedcmd.privs or { server = true }), "visitor cannot run /seed")

	core.log("action", "[admintest] DONE fails=" .. fails)
	core.request_shutdown("admintest done")
end)
