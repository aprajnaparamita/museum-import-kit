-- museumadmin: moderation tools for the museum's admins. Both commands need
-- the `server` privilege (museumaccess gives admins every privilege).
--
--   /players    a window listing everyone else online. Pick a player, then
--               teleport to them, kill them, or ban them (asks first). It
--               also switches spectator mode on and off.
--   /spectator  toggle: invisible to players, with fly (K) and noclip (H).
--
-- Spectator mode hides the admin's model, nametag, held items, minimap dot
-- and footsteps, and players can't punch them. It switches the admin to
-- creative, so mobs ignore them (Mineclonia mobs never target creative
-- players) and they take no damage. Their join/leave messages, and their
-- name in /status, are hidden from non-admins. It survives a relog, so an
-- admin can join unseen.

local ADMIN_PRIV = { server = true }
local META_KEY = "museumadmin:spectator"
local PANEL = "museumadmin:players"
local CONFIRM_BAN = "museumadmin:ban"
local SPECTATOR_PRIVS = { "fly", "noclip", "fast" }

museumadmin = {}

local spectators = {}   -- name -> true while online and spectating
local panel_state = {}  -- admin name -> { names = {...}, selected = name }
local hidden_children = setmetatable({}, { __mode = "k" })

-- Every property that lets other players see or touch a player.
local HIDDEN = {
	is_visible = false,
	pointable = false,
	makes_footstep_sound = false,
	show_on_minimap = false,
	nametag_color = { a = 0, r = 255, g = 255, b = 255 },
	nametag_bgcolor = { a = 0, r = 0, g = 0, b = 0 },
}

local function is_admin(name)
	return core.check_player_privs(name, ADMIN_PRIV)
end

function museumadmin.is_spectating(player)
	return player ~= nil and player:get_meta():get_string(META_KEY) ~= ""
end

-- Re-applied every step, not once: Mineclonia resets nametag_color on each
-- pose change (mcl_player/animations.lua), and mcl_wieldview shows the
-- held-item entity again whenever the item changes. Worldmods load after the
-- game, so this runs after those in the same server step.
local function enforce(player)
	local p = player:get_properties()
	if p.is_visible or p.pointable or p.makes_footstep_sound or p.show_on_minimap
		or (p.nametag_color and p.nametag_color.a ~= 0) then
		player:set_properties(HIDDEN)
	end
	for _, child in ipairs(player:get_children()) do
		if child:get_properties().is_visible then
			child:set_properties({ is_visible = false })
			hidden_children[child] = true
		end
	end
end

local function show_children(player)
	for _, child in ipairs(player:get_children()) do
		local ent = child:get_luaentity()
		if ent and ent.name == "mcl_wieldview:wieldview" then
			ent._item = nil -- wieldview re-decides visibility next step
		elseif hidden_children[child] then
			child:set_properties({ is_visible = true })
		end
		hidden_children[child] = nil
	end
end

function museumadmin.set_spectating(player, on)
	if on == museumadmin.is_spectating(player) then
		return
	end
	local name = player:get_player_name()
	local meta = player:get_meta()
	local privs = core.get_player_privs(name)

	if on then
		local props = player:get_properties()
		local saved = { props = {}, added_privs = {} }
		for key in pairs(HIDDEN) do
			saved.props[key] = props[key]
		end
		saved.gamemode = mcl_gamemode and mcl_gamemode.get_gamemode(player)
		for _, priv in ipairs(SPECTATOR_PRIVS) do
			if not privs[priv] then
				privs[priv] = true
				table.insert(saved.added_privs, priv)
			end
		end
		-- Save and hide first, so nothing below can leave the admin visible.
		meta:set_string(META_KEY, core.serialize(saved))
		spectators[name] = true
		enforce(player)
		core.set_player_privs(name, privs)
		if mcl_gamemode then
			mcl_gamemode.set_gamemode(player, "creative")
		end
		core.log("action", "[museumadmin] " .. name .. " entered spectator mode")
		return
	end

	local saved = core.deserialize(meta:get_string(META_KEY)) or {}
	local props = saved.props or {}
	meta:set_string(META_KEY, "")
	spectators[name] = nil
	player:set_properties({
		is_visible = props.is_visible ~= false,
		pointable = props.pointable ~= false,
		makes_footstep_sound = props.makes_footstep_sound ~= false,
		show_on_minimap = props.show_on_minimap ~= false,
		nametag_color = props.nametag_color or { a = 255, r = 255, g = 255, b = 255 },
		nametag_bgcolor = props.nametag_bgcolor or false,
	})
	show_children(player)
	if mcl_gamemode and saved.gamemode then
		mcl_gamemode.set_gamemode(player, saved.gamemode)
	end
	for _, priv in ipairs(saved.added_privs or {}) do
		privs[priv] = nil
	end
	core.set_player_privs(name, privs)
	core.log("action", "[museumadmin] " .. name .. " left spectator mode")
end

core.register_globalstep(function()
	for name in pairs(spectators) do
		local player = core.get_player_by_name(name)
		if player then
			enforce(player)
		end
	end
end)

core.register_on_joinplayer(function(player)
	if not museumadmin.is_spectating(player) then
		return
	end
	local name = player:get_player_name()
	if not is_admin(name) then
		museumadmin.set_spectating(player, false)
		return
	end
	spectators[name] = true
	enforce(player)
	core.chat_send_player(name, "[admin] You are in spectator mode: invisible to players. /spectator to leave.")
end)

core.register_on_leaveplayer(function(player)
	local name = player:get_player_name()
	spectators[name] = nil
	panel_state[name] = nil
end)

-- Hide a spectator's arrival and departure. builtin's own join/leave
-- callbacks call these, and run before this mod's callbacks.
local send_join_message = core.send_join_message
function core.send_join_message(name, ...)
	if museumadmin.is_spectating(core.get_player_by_name(name)) then
		return
	end
	return send_join_message(name, ...)
end

local send_leave_message = core.send_leave_message
function core.send_leave_message(name, ...)
	if spectators[name] or museumadmin.is_spectating(core.get_player_by_name(name)) then
		return
	end
	return send_leave_message(name, ...)
end

-- /status and the status line shown on joining list every client
-- ("... | clients: a, b, c"). Leave spectators out for non-admins.
local function strip_spectators(status)
	return (status:gsub("( | clients: )([^\n]*)", function(prefix, list)
		local keep = {}
		for n in list:gmatch("[^, ]+") do
			if not spectators[n] then
				keep[#keep + 1] = n
			end
		end
		return prefix .. table.concat(keep, ", ")
	end))
end

local get_server_status = core.get_server_status
function core.get_server_status(name, joined)
	local status = get_server_status(name, joined)
	if not status or (name and is_admin(name)) or next(spectators) == nil then
		return status
	end
	return strip_spectators(status)
end

core.register_chatcommand("spectator", {
	description = "Toggle spectator mode: invisible to players, fly (K) and noclip (H)",
	privs = ADMIN_PRIV,
	func = function(name)
		local player = core.get_player_by_name(name)
		if not player then
			return false, "You need to be in the game."
		end
		local on = not museumadmin.is_spectating(player)
		museumadmin.set_spectating(player, on)
		if on then
			return true, "[admin] Spectator mode on: players can't see you. Fly with K, noclip with H."
		end
		return true, "[admin] Spectator mode off: players can see you again."
	end,
})

-- The /players window.

local esc = core.formspec_escape

local function others_online(admin)
	local names = {}
	for _, p in ipairs(core.get_connected_players()) do
		local n = p:get_player_name()
		if n ~= admin then
			names[#names + 1] = n
		end
	end
	table.sort(names)
	return names
end

local function panel_formspec(admin)
	local st = panel_state[admin] or {}
	panel_state[admin] = st
	st.names = others_online(admin)
	local sel = st.selected and table.indexof(st.names, st.selected) or -1
	if sel == -1 then
		st.selected, sel = nil, 0
	end

	local fs = {
		"formspec_version[6]",
		"size[11,8.7]",
		"label[0.4,0.6;" .. esc(("Players online: %d"):format(#st.names)) .. "]",
	}
	if #st.names == 0 then
		fs[#fs + 1] = "label[0.4,1.4;Nobody else is online.]"
	else
		local items = {}
		for i, n in ipairs(st.names) do
			items[i] = esc(spectators[n] and (n .. "  (spectating)") or n)
		end
		fs[#fs + 1] = ("textlist[0.4,1;5.4,7.3;players;%s;%d;false]"):format(table.concat(items, ","), sel)
	end

	local detail = "Pick a player on the left."
	local target = st.selected and core.get_player_by_name(st.selected)
	if target then
		local pos = vector.round(target:get_pos())
		detail = ("%s\n\nPosition: %d, %d, %d\nHealth: %d"):format(
			st.selected, pos.x, pos.y, pos.z, target:get_hp())
	end
	local spectating = museumadmin.is_spectating(core.get_player_by_name(admin))
	fs[#fs + 1] = "textarea[6.2,1;4.4,2.2;;;" .. esc(detail) .. "]"
	fs[#fs + 1] = "button[6.2,3.5;4.4,0.8;teleport;Teleport to player]"
	fs[#fs + 1] = "button[6.2,4.5;4.4,0.8;kill;Kill player]"
	fs[#fs + 1] = "button[6.2,5.5;4.4,0.8;ban;Ban player...]"
	fs[#fs + 1] = "button[6.2,6.7;4.4,0.8;spectator;" ..
		(spectating and "Leave spectator mode" or "Enter spectator mode") .. "]"
	fs[#fs + 1] = "button[6.2,7.7;2.1,0.8;refresh;Refresh]"
	fs[#fs + 1] = "button_exit[8.5,7.7;2.1,0.8;close;Close]"
	return table.concat(fs)
end

local function ban_formspec(target)
	return table.concat({
		"formspec_version[6]",
		"size[8.5,3.6]",
		"label[0.4,0.7;" .. esc(("Ban %s?"):format(target)) .. "]",
		"label[0.4,1.3;" .. esc("Bans their IP address and disconnects them. Undo with /unban.") .. "]",
		"button[0.4,2.4;3.6,0.8;confirm;Ban]",
		"button[4.5,2.4;3.6,0.8;cancel;Cancel]",
	})
end

local function act(admin, action, target_name)
	local target = core.get_player_by_name(target_name)
	if not target then
		core.chat_send_player(admin, ("[admin] %s is no longer online."):format(target_name))
		return
	end
	local done
	if action == "teleport" then
		local me = core.get_player_by_name(admin)
		me:set_detach()
		me:set_pos(target:get_pos())
		done = "teleported to"
	elseif action == "kill" then
		if mcl_damage and mcl_damage.damage_player then
			-- out_of_world: what vanilla /kill uses; skips armor and totems
			mcl_damage.damage_player(target, target:get_hp() + 1000, { type = "out_of_world" })
		else
			target:set_hp(0, { type = "set_hp" })
		end
		done = "killed"
	elseif action == "ban" then
		if not core.ban_player(target_name) then
			core.chat_send_player(admin, ("[admin] Could not ban %s."):format(target_name))
			return
		end
		-- ban_player only records the IP ban; it doesn't disconnect
		core.kick_player(target_name, "You have been banned from the 2b2t Museum.")
		done = "banned"
	end
	core.log("action", ("[museumadmin] %s %s %s"):format(admin, done, target_name))
	core.chat_send_player(admin, ("[admin] You %s %s."):format(done, target_name))
end

core.register_chatcommand("players", {
	description = "Open the admin window: online players, teleport, kill, ban, spectator mode",
	privs = ADMIN_PRIV,
	func = function(name)
		core.show_formspec(name, PANEL, panel_formspec(name))
		return true
	end,
})

core.register_on_player_receive_fields(function(player, formname, fields)
	if formname ~= PANEL and formname ~= CONFIRM_BAN then
		return false
	end
	local admin = player:get_player_name()
	if not is_admin(admin) then
		return true
	end
	local st = panel_state[admin] or {}
	panel_state[admin] = st

	if formname == CONFIRM_BAN then
		if fields.confirm and st.ban_target then
			act(admin, "ban", st.ban_target)
		end
		st.ban_target = nil
		if fields.confirm or fields.cancel then
			core.show_formspec(admin, PANEL, panel_formspec(admin))
		end
		return true
	end

	if fields.players and st.names then
		local ev = core.explode_textlist_event(fields.players)
		if ev.type == "CHG" or ev.type == "DCL" then
			st.selected = st.names[ev.index]
		end
	end
	if fields.quit then
		return true
	end

	if fields.teleport or fields.kill or fields.ban then
		if not st.selected then
			core.chat_send_player(admin, "[admin] Pick a player first.")
		elseif fields.ban then
			st.ban_target = st.selected
			core.show_formspec(admin, CONFIRM_BAN, ban_formspec(st.selected))
			return true
		elseif fields.teleport then
			act(admin, "teleport", st.selected)
			core.close_formspec(admin, PANEL)
			return true
		else
			act(admin, "kill", st.selected)
		end
	elseif fields.spectator then
		museumadmin.set_spectating(player, not museumadmin.is_spectating(player))
	end
	core.show_formspec(admin, PANEL, panel_formspec(admin))
	return true
end)

-- Mineclonia's /seed tells anyone the world seed. With the seed, a player
-- can generate the natural world offline (ores, strongholds, terrain), and
-- with a seed-dependent layout, the base positions too. Admins only.
core.register_on_mods_loaded(function()
	if core.registered_chatcommands["seed"] then
		core.override_chatcommand("seed", { privs = ADMIN_PRIV })
	end
end)

-- For tests.
museumadmin._panel_formspec = panel_formspec
museumadmin._strip_spectators = strip_spectators
