core.Info("Hello HAProxy!\n")

-- User connected IP limitations will be in the last (ip_user_connected_list_items * flush_interval) secs.
local path_ips_list_count = 10
local ip_user_connected_list_items = 2
local flush_interval = 30 -- seconds
local connected_ip_log_interval = 10 * 60 -- seconds
local policy_path = "/haproxy-files/lists/connection-policy.v1"
-- A late or missing snapshot must not disconnect users who were already allowed.
local policy = {}
local policy_version = nil
local policy_time = 0
local policy_state = nil
local last_limit_warning = {}

local function getTimestamp()
    return os.time()
end

local last_flush = getTimestamp()
local last_connected_ip_log = getTimestamp()

local path_ips_list = {}
for i = 1, path_ips_list_count do
    path_ips_list[i] = {}
end



local function log(msg)
    core.Info(os.date('%Y-%m-%d %H:%M:%S') .. " " .. msg)
end

local function logWarn(msg)
    core.Warning(os.date('%Y-%m-%d %H:%M:%S') .. " " .. msg)
end

local function addToSet(set, key)
    set[key] = true
end

local function removeFromSet(set, key)
    set[key] = nil
end

local function setContains(set, key)
    return set[key] ~= nil
end


local function note_policy_state(state)
    if state == policy_state then
        return
    end
    if state == "current" then
        core.Info("Connection policy: " .. state)
    else
        core.Warning("Connection policy: " .. state)
    end
    policy_state = state
end

local function parse_policy(f)
    local header = f:read("*l") or ""
    local stamp, version, count = header:match("^v1 (%d+) (%x+) (%d+) %d+$")
    stamp, count = tonumber(stamp), tonumber(count)
    if not stamp or not count or #version ~= 32 or stamp > os.time() + 5 then
        return false
    end
    if version == policy_version then
        return true
    end

    local updated = {}
    local n = 0
    for line in f:lines() do
        local key, cap, expires = line:match("^(%x+) (%d+) (%d+)$")
        if not key or #key % 2 ~= 0 then
            return false
        end
        key = key:gsub("%x%x", function(pair)
            return string.char(tonumber(pair, 16))
        end)
        if updated[key] then
            return false
        end
        updated[key] = {cap = tonumber(cap), expires = tonumber(expires)}
        n = n + 1
    end
    if n ~= count then
        return false
    end
    policy, policy_version, policy_time = updated, version, stamp
    return true
end

local function refresh_policy()
    local loaded = false
    local f = io.open(policy_path, "r")
    if f then
        local ok, result = pcall(parse_policy, f)
        f:close()
        loaded = ok and result
    end
    local state = "current"
    if policy_time == 0 then
        state = "not loaded; admitting users until a snapshot is available"
    elseif not loaded then
        state = "read failed; keeping the last good snapshot"
    elseif os.time() - policy_time > 120 then
        state = "publisher late; keeping the last good snapshot"
    end
    note_policy_state(state)
end

core.register_init(refresh_policy)
core.register_task(function()
    while true do
        local ok, err = pcall(refresh_policy)
        if not ok then
            core.Warning("Connection policy refresh failed: " .. tostring(err))
        end
        core.msleep(5000)
    end
end)

local function getLength(set)
    local count = 0
    for _ in pairs(set) do
        count = count + 1
    end
    return count
end

-- Carrier-grade NAT ranges (ISPs that hand a real user a new IP on every
-- request/reconnect) are read from this file, one IPv4 CIDR per line
-- ("#" starts a comment). A request whose source IP falls inside one of
-- these ranges is counted, for connection-limit purposes, as coming from
-- the whole matching CIDR rather than from its individual IP - so a single
-- legit user isn't mistaken for many devices sharing an account.
local cgnat_ranges_file = "/usr/local/etc/haproxy/cgnat-ranges.lst"
-- Feature toggle written by the panel (advanced settings), default enabled
-- when the file is missing/empty. Content "0" disables the feature.
local cgnat_enabled_file = "/haproxy-files/lists/cgnat-enabled.lst"
local cgnat_ranges_reload_interval = 5 * 60 -- seconds
local cgnat_ranges = {}
local cgnat_enabled = true
local last_cgnat_ranges_reload = 0

local function ip_to_int(ip)
    local a, b, c, d = ip:match("^(%d+)%.(%d+)%.(%d+)%.(%d+)$")
    if a == nil then
        return nil
    end
    return tonumber(a) * 16777216 + tonumber(b) * 65536 + tonumber(c) * 256 + tonumber(d)
end

local function load_cgnat_ranges()
    local ranges = {}
    local f = io.open(cgnat_ranges_file, "r")
    if f == nil then
        return ranges
    end
    for line in f:lines() do
        line = line:gsub("#.*$", ""):gsub("^%s+", ""):gsub("%s+$", "")
        if line ~= "" then
            local ip_part, prefix_part = line:match("^([^/]+)/(%d+)$")
            local network = ip_part and ip_to_int(ip_part) or nil
            if network ~= nil and tonumber(prefix_part) ~= nil then
                table.insert(ranges, { network = network, prefix_len = tonumber(prefix_part), cidr = line })
            else
                logWarn("Ignoring invalid CIDR in cgnat-ranges.lst: '" .. line .. "'\n")
            end
        end
    end
    f:close()
    return ranges
end

local function load_cgnat_enabled()
    local f = io.open(cgnat_enabled_file, "r")
    if f == nil then
        return true
    end
    local content = f:read("*l")
    f:close()
    return content ~= "0"
end

local function reload_cgnat_ranges_if_needed()
    local now = getTimestamp()
    if now - last_cgnat_ranges_reload > cgnat_ranges_reload_interval then
        last_cgnat_ranges_reload = now
        cgnat_ranges = load_cgnat_ranges()
        cgnat_enabled = load_cgnat_enabled()
    end
end

-- Returns the key to use when counting this IP towards a user's connection
-- limit: the matching configured CGNAT CIDR, or the plain IP if none match.
local function get_ip_count_key(ip)
    reload_cgnat_ranges_if_needed()

    if not cgnat_enabled then
        return ip
    end

    local ip_int = ip_to_int(ip)
    if ip_int == nil then
        return ip -- not a parseable IPv4 address (e.g. IPv6): count as-is
    end

    for _, range in ipairs(cgnat_ranges) do
        local block_size = 2 ^ (32 - range.prefix_len)
        local range_start = range.network - (range.network % block_size)
        if ip_int >= range_start and ip_int < range_start + block_size then
            return range.cidr
        end
    end

    return ip
end

local whitelist_users = {}
local whitelist_domains = {}

local function flush_if_needed()
    local now = getTimestamp()
    local elapsed = now - last_flush
    if elapsed >= flush_interval or elapsed < 0 then
        local steps = elapsed < 0 and path_ips_list_count or math.min(path_ips_list_count, math.floor(elapsed / flush_interval))
        last_flush = now
        for i = path_ips_list_count, 1, -1 do
            path_ips_list[i] = i > steps and path_ips_list[i - steps] or {}
        end
    end
    if now - last_connected_ip_log > connected_ip_log_interval then
        last_connected_ip_log = now
        local total_ips = 0
        for _, ips in pairs(path_ips_list[path_ips_list_count]) do
            total_ips = total_ips + getLength(ips)
        end
        logWarn("Total connected ips: " .. total_ips .. "\n")
    end
end

local function auth_request(txn)
    txn:set_var("txn.auth_response_successful", true)
    local hostname = txn.f:req_hdr("Host")

    -- check if hostname is whitelisted
    if setContains(whitelist_domains, hostname) then
        log("Domain " .. hostname .. " is whitelisted\n")
        return
    end

    local user_ip = txn.f:src()
    local forwarded_ip = txn.f:req_hdr_ip("X-Forwarded-For", 1)

    -- check if X-Forwarded-For header is present
    if forwarded_ip ~= nil then
        -- log("X-Forwarded-For header is present: " .. forwarded_ip .. " for " .. user_ip .. "\n")
        user_ip = forwarded_ip
    else
        -- log("X-Forwarded-For header is not present for " .. user_ip .. "\n")
    end

    -- get http request path from Fetches class of haproxy
    local path = txn.f:path()
    path = string.gsub(path, "___", "/")

    -- get first part of path if path contains at least two slashes
    if string.find(path, "/", 2) ~= nil then
        local username = string.sub(path, 2, string.find(path, "/", 2) - 1)
        log("Fetch " .. username .. " (" .. path .. ") from '" .. user_ip .. "'\n")

        if setContains(whitelist_users, username) then
            log("User " .. username .. " is whitelisted\n")
            return
        end

        flush_if_needed()

        -- key used for connection counting: the raw IP, unless it falls in a
        -- configured CGNAT range, in which case the whole range counts as one
        local count_key = get_ip_count_key(user_ip)

        -- check if user is already in path_ips table, if not add a list of ips
        for i = 1, path_ips_list_count do
            if path_ips_list[i][username] == nil then
                path_ips_list[i][username] = {}
            end
        end
        
        -- check if user ip is already in path_ips table, if not add the ip to the list
        if not setContains(path_ips_list[1][username], count_key) then
            -- No snapshot, or this account is not in it yet: keep admitting.
            -- A panel or publisher hiccup must not degrade a user we cannot prove is over limit.
            local rule = policy_time ~= 0 and policy[username] or nil
            if rule ~= nil then
                local maxIps = rule.cap
                if rule.expires > 0 and os.time() >= rule.expires then
                    maxIps = 0
                end
                local recent = path_ips_list[ip_user_connected_list_items][username]
                local already_recent = setContains(recent, count_key)
                if maxIps <= 0 or (not already_recent and getLength(recent) >= maxIps) then
                    local now = os.time()
                    local previous = last_limit_warning[username]
                    if not previous or now < previous or now - previous >= 60 then
                        logWarn("User " .. username .. " has reached max number of " .. maxIps .. " ips. Will deny request from " .. user_ip .. " on " .. hostname .. "\n")
                        last_limit_warning[username] = now
                    end
                    txn:set_var("txn.auth_response_successful", false)
                    return
                end
            end

            for i = 1, path_ips_list_count do
                if not setContains(path_ips_list[i][username], count_key) then
                    addToSet(path_ips_list[i][username], count_key)
                end
            end
            log(username .. ": IP " .. user_ip .. " connected to " .. hostname .. " (counted as " .. count_key .. ")\n")
        end
    end
end


local function connected_ips_count(applet)
    local username = string.sub(applet.path, 2, string.find(applet.path, "/", 2) - 1)

    local response = "0"
    if path_ips_list[ip_user_connected_list_items][username] ~= nil then
        response = getLength(path_ips_list[ip_user_connected_list_items][username])
    end

    applet:set_status(200)
    applet:add_header("Content-Type", "text/plain")
    applet:add_header("Content-Length", string.len(response))
    applet:start_response()
    applet:send(response)
end

local function connected_ips_count_long(applet)
    local username = string.sub(applet.path, 2, string.find(applet.path, "/", 2) - 1)

    local response = "0"
    if path_ips_list[path_ips_list_count][username] ~= nil then
        response = getLength(path_ips_list[path_ips_list_count][username])
    end

    applet:set_status(200)
    applet:add_header("Content-Type", "text/plain")
    applet:add_header("Content-Length", string.len(response))
    applet:start_response()
    applet:send(response)
end

local function total_connected_ips_count(applet)
    total_ips = 0
    for username, ips in pairs(path_ips_list[ip_user_connected_list_items]) do
        total_ips = total_ips + getLength(ips)
    end
    
    local response = total_ips

    applet:set_status(200)
    applet:add_header("Content-Type", "text/plain")
    applet:add_header("Content-Length", string.len(response))
    applet:start_response()
    applet:send(response)
end

local function total_connected_ips_count_long(applet)
    total_ips = 0
    for username, ips in pairs(path_ips_list[path_ips_list_count]) do
        total_ips = total_ips + getLength(ips)
    end
    
    local response = total_ips

    applet:set_status(200)
    applet:add_header("Content-Type", "text/plain")
    applet:add_header("Content-Length", string.len(response))
    applet:start_response()
    applet:send(response)
end

local function total_connected_users_count(applet)
    local response = getLength(path_ips_list[ip_user_connected_list_items])

    applet:set_status(200)
    applet:add_header("Content-Type", "text/plain")
    applet:add_header("Content-Length", string.len(response))
    applet:start_response()
    applet:send(response)
end

local function total_connected_users_count_long(applet)
    local response = getLength(path_ips_list[path_ips_list_count])

    applet:set_status(200)
    applet:add_header("Content-Type", "text/plain")
    applet:add_header("Content-Length", string.len(response))
    applet:start_response()
    applet:send(response)
end 

core.register_service("connected-ips-count", "http", connected_ips_count)
core.register_service("connected-ips-count-long", "http", connected_ips_count_long)
core.register_service("total-connected-ips-count-long", "http", total_connected_ips_count_long)
core.register_service("total-connected-ips-count", "http", total_connected_ips_count)
core.register_service("total-connected-users-count-long", "http", total_connected_users_count_long)
core.register_service("total-connected-users-count", "http", total_connected_users_count)
core.register_action("auth-request", { "http-req" }, auth_request, 0)
