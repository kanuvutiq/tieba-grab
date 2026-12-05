local urlparse = require("socket.url")
local http = require("socket.http")
local https = require("ssl.https")
local cjson = require("cjson")

local item_dir = os.getenv("item_dir")
local warc_file_base = os.getenv("warc_file_base")
local item_map_raw = os.getenv("item_map") or "{}"
local ok_map, item_map = pcall(cjson.decode, item_map_raw)
if not ok_map or type(item_map) ~= "table" then
  item_map = {}
end

local item_type = nil
local item_value = nil
local item_name = nil
local current_tid = nil

local downloaded = {}
local addedtolist = {}
local abortgrab = false
local killgrab = false
local bad_items = {}
local retry_url = false

local PAGE_URL = "https://tiebac.baidu.com/c/f/pb/page?cmd=302001"
local FLOOR_URL = "https://tiebac.baidu.com/c/f/pb/floor?cmd=302002"
local AVATAR_BASE = "https://himg.bdimg.com/sys/portrait/item/"
local CLIENT_VERSION = "12.64.1.1"
local BOUNDARY = "-*endfield-"
local RN = 30

abort_item = function(item)
  abortgrab = true
  if not item then
    item = item_name
  end
  if item and not bad_items[item] then
    io.stdout:write("Aborting item " .. tostring(item) .. ".\n")
    io.stdout:flush()
    bad_items[item] = true
  end
end

read_file = function(file)
  if file then
    local f = io.open(file, "rb")
    if not f then
      return nil
    end
    local data = f:read("*all")
    f:close()
    return data
  end
  return nil
end

processed = function(url)
  return downloaded[url] or addedtolist[url] or false
end

-- Pure Lua 5.1 protobuf wire encoder/decoder (IEEE-754 double handles 53-bit ints exactly)
local function pb_varint(n)
  local out = {}
  n = math.floor(n)
  while n >= 128 do
    local rem = n % 128
    table.insert(out, string.char(rem + 128))
    n = math.floor(n / 128)
  end
  table.insert(out, string.char(n))
  return table.concat(out)
end

local function pb_field_varint(fnum, val)
  if not val or val == 0 then
    return ""
  end
  return pb_varint(fnum * 8) .. pb_varint(val)
end

local function pb_field_bytes(fnum, bytes)
  if not bytes or #bytes == 0 then
    return ""
  end
  return pb_varint(fnum * 8 + 2) .. pb_varint(#bytes) .. bytes
end

local function pack_common_req()
  return pb_field_varint(1, 2) .. pb_field_bytes(2, CLIENT_VERSION)
end

function pack_posts_request(tid, pn, rn)
  local data_req = pb_field_varint(4, tonumber(tid))
    .. pb_field_varint(13, rn or RN)
    .. pb_field_varint(18, tonumber(pn))
    .. pb_field_bytes(25, pack_common_req())
  return pb_field_bytes(1, data_req)
end

function pack_comments_request(tid, pid, pn)
  local data_req = pb_field_varint(1, tonumber(tid))
    .. pb_field_varint(2, tonumber(pid))
    .. pb_field_varint(4, tonumber(pn))
    .. pb_field_bytes(9, pack_common_req())
  return pb_field_bytes(1, data_req)
end

local function multipart_body(payload)
  return "--" .. BOUNDARY .. "\r\n"
    .. 'Content-Disposition: form-data; name="data"; filename="file"\r\n'
    .. "Content-Type: application/octet-stream\r\n\r\n"
    .. payload
    .. "\r\n--" .. BOUNDARY .. "--\r\n"
end

local function read_varint(buf, pos)
  local val = 0
  local mult = 1
  while pos <= #buf do
    local b = string.byte(buf, pos)
    pos = pos + 1
    local low = b % 128
    val = val + low * mult
    if b < 128 then
      return val, pos
    end
    mult = mult * 128
  end
  return val, pos
end

local function decode_fields(buf)
  local out = {}
  local pos = 1
  local len = #buf
  while pos <= len do
    local tag, npos = read_varint(buf, pos)
    pos = npos
    local wire = tag % 8
    local fnum = math.floor(tag / 8)
    local val = nil
    if wire == 0 then
      val, pos = read_varint(buf, pos)
    elseif wire == 2 then
      local flen, p2 = read_varint(buf, pos)
      pos = p2 + flen
      val = string.sub(buf, p2, pos - 1)
    elseif wire == 1 then
      pos = pos + 8
    elseif wire == 5 then
      pos = pos + 4
    else
      break
    end
    if val ~= nil then
      if not out[fnum] then
        out[fnum] = {}
      end
      table.insert(out[fnum], val)
    end
  end
  return out
end

local function first_int(fmap, fnum)
  return (fmap[fnum] and type(fmap[fnum][1]) == "number") and fmap[fnum][1] or 0
end

local function first_str(fmap, fnum)
  return (fmap[fnum] and type(fmap[fnum][1]) == "string") and fmap[fnum][1] or nil
end

local function collect_content_images(frags_raw, queue_url)
  for _, fraw in ipairs(frags_raw or {}) do
    local f = decode_fields(fraw)
    local t = first_int(f, 1)
    if t == 3 or t == 20 then
      local u = first_str(f, 25) or first_str(f, 9) or first_str(f, 8) or first_str(f, 4)
      if u and string.match(u, "^https?://") then
        queue_url(u)
      end
    end
  end
end

local function queue_avatar(portrait, queue_url)
  if portrait and portrait ~= "" then
    local clean = string.match(portrait, "^([^?]+)") or portrait
    if clean ~= "" then
      queue_url(AVATAR_BASE .. clean)
    end
  end
end

find_item = function(url)
  local raw = item_map[url]
  if not raw and string.sub(url, 1, 12) == "item-name://" then
    raw = string.sub(url, 13)
  end
  if raw then
    local tid = string.match(raw, "^thread:(%d+)$")
    if tid then
      return {["type"] = "thread", ["value"] = tid, ["raw"] = raw}
    end
  end
  return nil
end

set_item = function(url)
  local found = find_item(url)
  if found then
    item_type = found["type"]
    item_value = found["value"]
    current_tid = found["value"]
    if found["raw"] ~= item_name then
      abortgrab = false
      retry_url = false
      item_name = found["raw"]
      print("Archiving item " .. item_name)
    end
  end
end

allowed = function(url, parenturl)
  if not url or string.match(url, "^mailto:") or string.match(url, "^javascript:") then
    return false
  end
  return string.match(url, "^https?://") ~= nil
end

wget.callbacks.download_child_p = function(urlpos, parent, depth, start_url_parsed, iri, verdict, reason)
  return false
end

local function queue_post_pb(urls, url, payload)
  table.insert(urls, {
    url = url,
    method = "POST",
    body_data = multipart_body(payload),
    headers = {
      ["Content-Type"] = "multipart/form-data; boundary=" .. BOUNDARY,
      ["x_bd_data_type"] = "protobuf",
    },
  })
end

wget.callbacks.get_urls = function(file, url, is_css, iri)
  local urls = {}
  downloaded[url] = true
  if abortgrab then
    return urls
  end

  local seen = {}
  local function queue_url(u)
    if not u or u == "" or seen[u] or processed(u) then
      return
    end
    seen[u] = true
    addedtolist[u] = true
    table.insert(urls, {url = u})
  end

  local raw = read_file(file) or ""

  -- Posts API (/c/f/pb/page?cmd=302001)
  if string.sub(url, 1, #PAGE_URL) == PAGE_URL then
    local top = decode_fields(raw)
    if top[2] and top[2][1] then
      local err_f = top[1] and top[1][1] and decode_fields(top[1][1]) or {}
      if first_int(err_f, 1) ~= 0 then
        return urls
      end
      local data = decode_fields(top[2][1])
      local page_f = data[3] and data[3][1] and decode_fields(data[3][1]) or {}
      local cur_pn = first_int(page_f, 3)
      local total_page = first_int(page_f, 5)
      local thread_f = data[8] and data[8][1] and decode_fields(data[8][1]) or {}
      local tid = first_int(thread_f, 1)
      if tid == 0 and current_tid then
        tid = tonumber(current_tid) or 0
      end

      if cur_pn == 1 and thread_f[79] and thread_f[79][1] then
        local vid_f = decode_fields(thread_f[79][1])
        local vurl = first_str(vid_f, 2)
        if vurl and string.match(vurl, "^https?://") then
          queue_url(vurl)
        end
      end

      for _, uraw in ipairs(data[13] or {}) do
        local uf = decode_fields(uraw)
        queue_avatar(first_str(uf, 5), queue_url)
      end

      local posts = data[6] or {}
      for _, praw in ipairs(posts) do
        local pf = decode_fields(praw)
        local pid = first_int(pf, 1)
        local sub_num = first_int(pf, 13)
        collect_content_images(pf[5], queue_url)
        if sub_num > 0 and tid > 0 and pid > 0 then
          queue_post_pb(urls, FLOOR_URL, pack_comments_request(tid, pid, 1))
        end
      end

      if tid > 0 and #posts > 0 and (total_page == 0 or cur_pn < total_page) and cur_pn < 2000 then
        queue_post_pb(urls, PAGE_URL, pack_posts_request(tid, cur_pn + 1, RN))
      end
    elseif current_tid then
      -- Initial dummy GET of PAGE_URL -> seed POST page 1
      queue_post_pb(urls, PAGE_URL, pack_posts_request(current_tid, 1, RN))
    end
    return urls
  end

  -- Floor sub-comments API (/c/f/pb/floor?cmd=302002)
  if url == FLOOR_URL then
    local top = decode_fields(raw)
    local err_f = top[1] and top[1][1] and decode_fields(top[1][1]) or {}
    if first_int(err_f, 1) ~= 0 or not (top[2] and top[2][1]) then
      return urls
    end
    local data = decode_fields(top[2][1])
    local page_f = data[1] and data[1][1] and decode_fields(data[1][1]) or {}
    local cur_pn = first_int(page_f, 3)
    local post_f = data[3] and data[3][1] and decode_fields(data[3][1]) or {}
    local pid = first_int(post_f, 1)
    local thread_f = data[5] and data[5][1] and decode_fields(data[5][1]) or {}
    local tid = first_int(thread_f, 1)
    if tid == 0 and current_tid then
      tid = tonumber(current_tid) or 0
    end

    local subposts = data[4] or {}
    for _, sraw in ipairs(subposts) do
      local sf = decode_fields(sraw)
      collect_content_images(sf[2], queue_url)
      if sf[7] and sf[7][1] then
        local uf = decode_fields(sf[7][1])
        queue_avatar(first_str(uf, 5), queue_url)
      end
    end
    if #subposts > 0 and tid > 0 and pid > 0 and cur_pn > 0 and cur_pn < 2000 then
      queue_post_pb(urls, FLOOR_URL, pack_comments_request(tid, pid, cur_pn + 1))
    end
  end

  return urls
end

wget.callbacks.write_to_warc = function(url, http_stat)
  local status_code = http_stat["statcode"]
  local url_str = url["url"]
  set_item(url_str)
  if not item_name then
    abort_item()
    return false
  end

  if status_code == 429 or status_code >= 500 or status_code == 0 then
    retry_url = true
    return false
  end
  if status_code ~= 200 then
    return false
  end

  if string.sub(url_str, 1, #PAGE_URL) == PAGE_URL or url_str == FLOOR_URL then
    local raw = read_file(http_stat["local_file"]) or ""
    local top = decode_fields(raw)
    if not (top[2] and top[2][1]) then
      return false
    end
    local err_f = top[1] and top[1][1] and decode_fields(top[1][1]) or {}
    if first_int(err_f, 1) ~= 0 then
      return false
    end
  end

  retry_url = false
  return true
end

wget.callbacks.httploop_result = function(url, err, http_stat)
  local status_code = http_stat["statcode"]
  local url_str = url["url"]
  if killgrab then
    return wget.actions.ABORT
  end
  if string.sub(url_str, 1, 12) == "item-name://" then
    set_item(url_str)
    return wget.actions.ABORT
  end
  set_item(url_str)
  if abortgrab then
    return wget.actions.ABORT
  end
  if retry_url or status_code == 0 or status_code == 429 or status_code >= 500 then
    retry_url = false
    os.execute("sleep 3")
    abort_item()
    return wget.actions.ABORT
  end
  downloaded[url_str] = true
  return wget.actions.NOTHING
end

wget.callbacks.finish = function(start_time, end_time, wall_time, numurls, total_downloaded_bytes, total_multi_items)
  local bad_items_file = item_dir .. "/" .. warc_file_base .. "_bad-items.txt"
  local f = io.open(bad_items_file, "w")
  if f then
    for k, _ in pairs(bad_items) do
      f:write(k .. "\n")
    end
    f:close()
  end
end

wget.callbacks.before_exit = function(exit_status, exit_status_string)
  if killgrab then
    return wget.exits.IO_FAIL
  end
  return exit_status
end
