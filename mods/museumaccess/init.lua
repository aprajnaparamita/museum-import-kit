-- museumaccess: who may join the 2b2t museum play server, and who is admin.
--
-- While the museum is closed (the default) only ADMINS may join. Set
-- `museumaccess_open = true` in the server conf and restart to let
-- everyone in.
--
-- ADMINS hold every admin privilege (server, privs, ban, kick, warp, ...),
-- re-granted on each join. The conf's `name` setting already makes one
-- player the engine's admin; this keeps it true for every name here and
-- stores the grant, so it doesn't hang on that one setting.
--
-- On first start it creates the admins' accounts from
-- <world>/museumaccess_password.txt (then deletes that file), so nobody
-- can claim an admin name before its owner logs in.
local ADMINS = { dara = true }
local OPEN = core.settings:get_bool("museumaccess_open", false)

core.register_on_prejoinplayer(function(name)
	if not OPEN and not ADMINS[name] then
		return "The 2b2t Museum is not open to visitors yet. Check back soon!"
	end
end)

core.register_on_joinplayer(function(player)
	local name = player:get_player_name()
	if not ADMINS[name] then
		return
	end
	local privs = core.get_player_privs(name)
	local changed = false
	-- give_to_admin is filled in for every privilege at registration
	-- (builtin/game/privileges.lua); a mod's opt-out stays respected.
	for priv, def in pairs(core.registered_privileges) do
		if def.give_to_admin and not privs[priv] then
			privs[priv] = true
			changed = true
		end
	end
	if changed then
		core.set_player_privs(name, privs)
		core.log("action", "[museumaccess] granted admin privileges to " .. name)
	end
end)

-- create_auth is disallowed during script init, so run on the first step
core.after(0, function()
local pwfile = core.get_worldpath() .. "/museumaccess_password.txt"
local f = io.open(pwfile, "r")
if f then
	local pw = f:read("*l")
	f:close()
	if pw and pw ~= "" then
		local auth = core.get_auth_handler()
		for name in pairs(ADMINS) do
			local hash = core.get_password_hash(name, pw)
			if auth.get_auth(name) then
				auth.set_password(name, hash)
			else
				auth.create_auth(name, hash)
			end
			core.log("action", "[museumaccess] password set for " .. name)
		end
	end
	os.remove(pwfile)
end
end)
