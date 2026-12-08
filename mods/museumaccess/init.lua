-- museumaccess: private play server for the 2b2t museum world.
-- Only names in ALLOWED may join. On first start it creates the owner's
-- account from <world>/museumaccess_password.txt (then deletes that file),
-- so nobody can claim the name before the owner logs in.
local ALLOWED = { dara = true }

core.register_on_prejoinplayer(function(name)
	if not ALLOWED[name] then
		return "This is a private server."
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
		for name in pairs(ALLOWED) do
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
