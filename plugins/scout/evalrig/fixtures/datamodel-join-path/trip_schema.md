# Trip tables (synthetic)
trips(id, folder_id -> folders.id, status)
trip_sites(id, trip_id -> trips.id, site_id -> sites.id)
trip_users(id, email, phone, first_name, last_name)            -- personal data lives here
trip_contacts(id, trip_id -> trips.id, user_id -> trip_users.id, is_primary bool,
              receives_updates bool, preferences jsonb {"email": true, "sms": true})
trip_user_roles(id, contact_id -> trip_contacts.id, role)
trip_events(id, trip_id -> trips.id, kind, payload jsonb)

# calculations
TripContact.textable? = preferences.sms == true AND trip_users.phone IS NOT NULL
Recipients(:email) = contacts with receives_updates AND preferences.email AND trip_users.email present
Recipients(:sms)   = contacts with receives_updates AND textable?
