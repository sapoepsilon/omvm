local function is_vm_viewer(w)
  local c = (w and w.class or ""):lower()
  return c:find("vncviewer", 1, true) ~= nil or c == "org.omvm.omac"
end
local function is_vm(w)
  return is_vm_viewer(w) or (w and (w.class or ""):lower() == "reims-vgpu") or false
end
local function vm_window()
  local viewer = nil
  for _, w in ipairs(hl.get_windows() or {}) do
    if (w.class or ""):lower() == "reims-vgpu" then return w end
    if is_vm_viewer(w) and not viewer then viewer = w end
  end
  return viewer
end
local function vm_last_host()
  local best = nil
  for _, w in ipairs(hl.get_windows() or {}) do
    local h = w.focus_history_id or -1
    if h >= 0 and not is_vm(w) and (not best or h < best.focus_history_id) then best = w end
  end
  return best
end
local function vm_leave(ws)
  hl.dispatch(hl.dsp.submap("reset"))
  if ws then
    hl.dispatch(hl.dsp.focus({ workspace = ws }))
    return
  end
  local back = vm_last_host()
  if back then
    hl.dispatch(hl.dsp.focus({ window = "address:" .. back.address }))
  else
    hl.dispatch(hl.dsp.focus({ workspace = "previous" }))
  end
end
hl.bind("CTRL + ALT + M", function()
  if is_vm(hl.get_active_window()) then
    vm_leave()
  else
    local w = vm_window()
    if w then
      hl.dispatch(hl.dsp.focus({ window = "address:" .. w.address }))
    else
      hl.exec_cmd("omvm show")
    end
  end
end, { dont_inhibit = true, submap_universal = true, description = "macOS VM <-> Omarchy" })
for i = 1, 5 do
  hl.bind("CTRL + ALT + " .. i, function() vm_leave(i) end,
    { dont_inhibit = true, submap_universal = true, description = "Leave the macOS VM for workspace " .. i })
end
hl.define_submap("macos-vm", function()
  hl.bind("CTRL + ALT + ESCAPE", hl.dsp.submap("reset"))
end)
hl.on("window.active", function(w)
  local inside = hl.get_current_submap() == "macos-vm"
  if is_vm_viewer(w) and not inside then
    hl.dispatch(hl.dsp.submap("macos-vm"))
  elseif not is_vm_viewer(w) and inside then
    hl.dispatch(hl.dsp.submap("reset"))
  end
end)
