-- ==========================================
-- HAMMER OF MODDING: UNIVERSAL EDITION
-- Работает с ЛЮБЫМ билдом GTA SA
-- ] = Меню | [ = 1-е лицо | P = Автобег | ' = Невинность
-- ==========================================

local mimgui_ok, mimgui = pcall(require, 'mimgui')
if not mimgui_ok then
    print("[ОШИБКА] mimgui не найден!")
    return
end

local menu_open_ptr = mimgui.new.bool(false)
local first_person = false
local auto_run = false
local innocence_mode = false
local ped_cache = nil

-- УНИВЕРСАЛЬНАЯ ФУНКЦИЯ ПОЛУЧЕНИЯ ПЕДА
function getMyPed()
    -- Пробуем разные способы
    if ped_cache and doesCharExist(ped_cache) then
        return ped_cache
    end
    
    -- Способ 1: PlayerPed(0)
    local ok1, ped1 = pcall(function() return PlayerPed(0) end)
    if ok1 and ped1 then
        ped_cache = ped1
        return ped1
    end
    
    -- Способ 2: playerPed (глобальная переменная)
    if playerPed and doesCharExist(playerPed) then
        ped_cache = playerPed
        return playerPed
    end
    
    -- Способ 3: Через opcode 0x0227 (get_player_char)
    local handle = {}
    local ok3 = pcall(function() opcode(0x0227, 0, handle) end)
    if ok3 and handle[1] and doesCharExist(handle[1]) then
        ped_cache = handle[1]
        return handle[1]
    end
    
    return nil
end

local items = {
    "Спавн: Hunter",
    "Спавн: Hydra",
    "Спавн: Jetpack",
    "Спавн: Rhino Tank",
    "Все оружие + Броня",
    "Бесконечные патроны",
    "Погода: Солнечно",
    "Погода: Дождь",
    "Погода: Туман",
    "Время: Полдень",
    "Время: Полночь",
    "Невинность [ВКЛ/ВЫКЛ]",
    "1-е лицо [ВКЛ/ВЫКЛ]",
    "Автобег [ВКЛ/ВЫКЛ]"
}

function main()
    while true do
        wait(0)
        
        local ped = getMyPed()
        if not ped then
            -- Игрок ещё не загружен, ждём
            goto continue
        end
        
        -- ] (221) = Меню
        if isKeyJustPressed(221) then
            menu_open_ptr[0] = not menu_open_ptr[0]
            print(menu_open_ptr[0] and "~g~МЕНЮ ОТКРЫТО (])" or "~r~МЕНЮ ЗАКРЫТО")
        end
        
        -- [ (219) = Первое лицо
        if isKeyJustPressed(219) then
            first_person = not first_person
            if first_person then
                setCameraBehindPlayer()
                print("~g~1-е ЛИЦО: ВКЛ ([)")
            else
                restoreCamera()
                print("~r~1-е ЛИЦО: ВЫКЛ ([)")
            end
        end
        
        -- P (80) = Автобег
        if isKeyJustPressed(80) then
            auto_run = not auto_run
            print(auto_run and "~g~АВТОБЕГ: ВКЛ (P)" or "~r~АВТОБЕГ: ВЫКЛ (P)")
        end
        
        -- ' (222) = Невинность (вне меню)
        if not menu_open_ptr[0] and isKeyJustPressed(222) then
            innocence_mode = not innocence_mode
            setCharNeverTargetted(ped, innocence_mode)
            print(innocence_mode and "~y~НЕВИННОСТЬ: ВКЛ (')" or "~r~НЕВИННОСТЬ: ВЫКЛ (')")
        end
        
        if innocence_mode then
            setPlayerWantedLevel(0, 0)
        end
        
        if auto_run and not menu_open_ptr[0] then
            setCharRunning(ped, true)
        end
        
        ::continue::
    end
end

function doAction(index)
    local ped = getMyPed()
    if not ped then 
        print("~r~Игрок не найден!")
        return 
    end
    local x, y, z = getCharCoordinates(ped)
    
    if index == 1 then
        local car = createCar(425, x + 5, y, z)
        if car then warpCharIntoCar(ped, car) end
        print("~g~Hunter заспавнен!")
    elseif index == 2 then
        local car = createCar(575, x + 5, y, z)
        if car then warpCharIntoCar(ped, car) end
        print("~g~Hydra заспавнена!")
    elseif index == 3 then
        giveWeapon(0, 24, 999)
        print("~g~Jetpack получен!")
    elseif index == 4 then
        local car = createCar(432, x + 5, y, z)
        if car then warpCharIntoCar(ped, car) end
        print("~g~Rhino заспавнен!")
    elseif index == 5 then
        for i = 1, 46 do giveWeapon(0, i, 999) end
        setPlayerArmour(0, 100)
        print("~g~Все оружие + броня!")
    elseif index == 6 then
        setPlayerInfiniteAmmoClip(0, true)
        print("~g~Бесконечные патроны!")
    elseif index == 7 then
        setWeatherNow(0)
        print("~g~Солнечно!")
    elseif index == 8 then
        setWeatherNow(7)
        print("~g~Дождь!")
    elseif index == 9 then
        setWeatherNow(9)
        print("~g~Туман!")
    elseif index == 10 then
        setTimeOfDay(12, 0)
        print("~g~Полдень!")
    elseif index == 11 then
        setTimeOfDay(0, 0)
        print("~g~Полночь!")
    elseif index == 12 then
        innocence_mode = not innocence_mode
        setCharNeverTargetted(ped, innocence_mode)
        print(innocence_mode and "~y~НЕВИННОСТЬ: ВКЛ" or "~r~НЕВИННОСТЬ: ВЫКЛ")
    elseif index == 13 then
        first_person = not first_person
        if first_person then setCameraBehindPlayer() else restoreCamera() end
        print(first_person and "~g~1-е ЛИЦО: ВКЛ" or "~r~1-е ЛИЦО: ВЫКЛ")
    elseif index == 14 then
        auto_run = not auto_run
        print(auto_run and "~g~АВТОБЕГ: ВКЛ" or "~r~АВТОБЕГ: ВЫКЛ")
    end
end

mimgui.OnFrame(function() return menu_open_ptr[0] end, function()
    local ok, err = pcall(function()
        mimgui.Begin('HAMMER OF MODDING', menu_open_ptr)
        mimgui.Text('Keys: ] menu | [ camera | P run | apostrophe innocence')
        mimgui.Separator()
        for i = 1, #items do
            if mimgui.Button(items[i]) then
                doAction(i)
            end
        end
        mimgui.End()
    end)
    if not ok then
        pcall(function() mimgui.End() end)
        print("[mimgui err] " .. tostring(err))
    end
end)
