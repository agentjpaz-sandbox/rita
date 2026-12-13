# Folder side (synthetic)
folders(id, site_id -> sites.id, owner_user_id -> users.id)
sites(id, address_id -> addresses.id, year_built, state, city)
users(id, email, ...)  -- app accounts, distinct from trip_users
