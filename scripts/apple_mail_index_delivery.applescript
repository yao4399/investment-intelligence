on run argv
    set mode to item 1 of argv
    set recipientAddress to item 2 of argv
    set subjectText to item 3 of argv
    set sentName to item 4 of argv
    tell application "Mail"
        if (count of accounts) is not 1 then error "Apple 邮件须恰好有一个已配置的发信账号"
        set selectedAccount to item 1 of accounts
        set sentBox to first mailbox of selectedAccount whose name is sentName
        if mode is "check" then
            set matches to every message of sentBox whose subject is subjectText
            repeat with oneMessage in matches
                if (address of every to recipient of oneMessage) contains recipientAddress then return "FOUND"
            end repeat
            return "NOT_FOUND"
        end if
        if mode is not "send" then error "不支持的邮件操作"
        set bodyPath to item 5 of argv
        set bodyText to read (POSIX file bodyPath) as «class utf8»
        set outgoing to make new outgoing message with properties {subject:subjectText, content:bodyText, visible:false}
        tell outgoing
            make new to recipient at end of to recipients with properties {address:recipientAddress}
            send
        end tell
    end tell
    return "SEND_REQUESTED"
end run
