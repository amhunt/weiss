-- Experimental native title adapter. Python validates UUID/title/hash before and after.
-- Uses normal app controls; never writes Apple's database or recording filenames.
on run argv
    set oldTitle to item 1 of argv
    set newTitle to item 2 of argv
    tell application "Voice Memos" to activate
    tell application "System Events"
        tell process "Voice Memos"
            if not (exists window 1) then error "Open All Recordings in Voice Memos first."
            set searchField to missing value
            repeat with el in entire contents of window 1
                try
                    if value of attribute "AXSubrole" of el is "AXSearchField" then set searchField to el
                end try
            end repeat
            if searchField is missing value then error "Cannot locate Voice Memos search. UI may have changed."
            set value of attribute "AXValue" of searchField to oldTitle
            delay 0.5
            set matches to {}
            repeat with el in entire contents of window 1
                try
                    if value of attribute "AXRole" of el is "AXButton" then
                        set labelText to value of attribute "AXDescription" of el
                        if labelText starts with (oldTitle & ", ") then set end of matches to el
                    end if
                end try
            end repeat
            if (count matches) is not 1 then error "Recording missing or ambiguous in the current view. No title changed."
            perform action "AXPress" of item 1 of matches
            delay 0.2
            perform action "AXPress" of item 1 of matches
            delay 0.3
            set titleField to missing value
            repeat with el in entire contents of window 1
                try
                    if value of attribute "AXRole" of el is "AXTextField" then
                        if el is not searchField and value of attribute "AXValue" of el is oldTitle then set titleField to el
                    end if
                end try
            end repeat
            if titleField is missing value then error "Cannot locate the editable recording title. No title changed."
            set value of attribute "AXFocused" of titleField to true
            set value of attribute "AXValue" of titleField to newTitle
            key code 36
            delay 0.3
        end tell
    end tell
end run
