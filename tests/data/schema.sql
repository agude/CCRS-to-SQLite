PRAGMA user_version = 4;

CREATE TABLE crashes (
    collision_id INTEGER PRIMARY KEY,
    report_number TEXT,
    report_version INTEGER,
    is_preliminary INTEGER,
    ncic_code TEXT,
    crash_date TEXT,
    crash_time TEXT,
    crash_time_description TEXT,
    crash_time_merged TEXT,
    beat TEXT,
    city_id INTEGER,
    city_code TEXT,
    city_name TEXT,
    county_code INTEGER,
    city_is_active INTEGER,
    city_is_incorporated INTEGER,
    collision_type_code TEXT,
    collision_type_description TEXT,
    collision_type_other_description TEXT,
    day_of_week TEXT,
    dispatch_notified TEXT,
    has_photographs INTEGER,
    hit_run TEXT,
    is_attachments_mailed INTEGER,
    is_deleted INTEGER,
    is_highway_related INTEGER,
    is_tow_away INTEGER,
    judicial_district TEXT,
    motor_vehicle_involved_with_code TEXT,
    motor_vehicle_involved_with_description TEXT,
    motor_vehicle_involved_with_other_description TEXT,
    number_injured INTEGER,
    number_killed INTEGER,
    weather_1 TEXT,
    weather_2 TEXT,
    road_condition_1 TEXT,
    road_condition_1_detail TEXT,
    road_condition_2 TEXT,
    road_condition_2_detail TEXT,
    special_condition TEXT,
    lighting_code TEXT,
    lighting_description TEXT,
    latitude REAL,
    longitude REAL,
    milepost_direction TEXT,
    milepost_distance REAL,
    milepost_marker TEXT,
    milepost_unit_of_measure TEXT,
    pedestrian_action_code TEXT,
    pedestrian_action_description TEXT,
    prepared_date TEXT,
    primary_collision_factor_code TEXT,
    primary_collision_factor_violation TEXT,
    primary_collision_factor_is_cited INTEGER,
    primary_collision_party_number INTEGER,
    primary_road TEXT,
    reporting_district TEXT,
    reporting_district_code TEXT,
    reviewed_date TEXT,
    roadway_surface_code TEXT,
    secondary_direction TEXT,
    secondary_distance REAL,
    secondary_road TEXT,
    secondary_unit_of_measure TEXT,
    sketch_description TEXT,
    traffic_control_device_code TEXT,
    created_date TEXT,
    modified_date TEXT,
    is_county_road INTEGER,
    is_freeway INTEGER,
    chp_555_version INTEGER,
    is_additional_object_struck INTEGER,
    notification_date TEXT,
    notification_time TEXT,
    notification_time_description TEXT,
    notification_time_merged TEXT,
    has_digital_media_files INTEGER,
    evidence_number TEXT,
    is_location_refer_to_narrative INTEGER,
    is_aoi_one_same_as_location INTEGER
) STRICT;

CREATE TABLE parties (
    party_id INTEGER PRIMARY KEY,
    collision_id INTEGER REFERENCES crashes(collision_id),
    party_number INTEGER,
    party_type TEXT,
    is_at_fault INTEGER,
    is_on_duty_emergency_vehicle INTEGER,
    is_hit_and_run INTEGER,
    airbag_code TEXT,
    airbag_description TEXT,
    safety_equipment_code TEXT,
    safety_equipment_description TEXT,
    special_information TEXT,
    other_associate_factor TEXT,
    inattention TEXT,
    direction_of_travel TEXT,
    street_or_highway_name TEXT,
    speed_limit INTEGER,
    movement_preceding_collision_code TEXT,
    movement_preceding_collision_description TEXT,
    sobriety_drug_physical_code_1 TEXT,
    sobriety_drug_physical_description_1 TEXT,
    sobriety_drug_physical_code_2 TEXT,
    sobriety_drug_physical_description_2 TEXT,
    gender_code TEXT,
    gender_description TEXT,
    stated_age INTEGER,
    driver_license_class TEXT,
    driver_license_state_code TEXT,
    race_code TEXT,
    race_description TEXT,
    lane TEXT,
    thru_lanes INTEGER,
    total_lanes INTEGER,
    is_dre_conducted INTEGER
) STRICT;

CREATE TABLE vehicles (
    party_id INTEGER REFERENCES parties(party_id),
    collision_id INTEGER REFERENCES crashes(collision_id),
    vehicle_number INTEGER,
    type_id INTEGER,
    type_description TEXT,
    year INTEGER,
    make_raw TEXT,
    make TEXT,
    model TEXT,
    color_raw TEXT,
    color TEXT,
    color_secondary TEXT,
    is_towed INTEGER,
    PRIMARY KEY (party_id, vehicle_number)
) STRICT;

CREATE TABLE injured_witness_passengers (
    injured_witness_passenger_id INTEGER PRIMARY KEY,
    collision_id INTEGER REFERENCES crashes(collision_id),
    party_number INTEGER,
    stated_age INTEGER,
    gender_code TEXT,
    gender_description TEXT,
    race_code TEXT,
    race_description TEXT,
    is_witness_only INTEGER,
    is_passenger_only INTEGER,
    extent_of_injury_code TEXT,
    injured_person_type TEXT,
    seat_position TEXT,
    seat_position_other TEXT,
    seat_position_description TEXT,
    airbag_code TEXT,
    airbag_description TEXT,
    safety_equipment_code TEXT,
    safety_equipment_description TEXT,
    ejected TEXT,
    is_vovc_notified INTEGER
) STRICT;

CREATE TABLE crash_special_conditions (
    collision_id INTEGER REFERENCES crashes(collision_id),
    special_condition TEXT,
    PRIMARY KEY (collision_id, special_condition)
) STRICT;

CREATE TABLE party_special_information (
    party_id INTEGER REFERENCES parties(party_id),
    special_information TEXT,
    PRIMARY KEY (party_id, special_information)
) STRICT;

CREATE TABLE party_other_associate_factors (
    party_id INTEGER REFERENCES parties(party_id),
    other_associate_factor TEXT,
    other_associate_factor_detail TEXT,
    PRIMARY KEY (party_id, other_associate_factor)
) STRICT;

CREATE TABLE metadata (
    record_type TEXT NOT NULL,
    table_name TEXT NOT NULL,
    source_file TEXT,
    year_label TEXT,
    rows_read INTEGER,
    rows_loaded INTEGER,
    rows_skipped INTEGER,
    orphan_rows INTEGER,
    converter_version TEXT NOT NULL,
    loaded_at_utc TEXT NOT NULL,
    CHECK (record_type IN ('file_load', 'orphan_count'))
) STRICT;

CREATE INDEX index_crashes_crash_date ON crashes (crash_date);

CREATE INDEX index_crashes_city_code ON crashes (city_code);

CREATE INDEX index_crashes_county_code ON crashes (county_code);

CREATE INDEX index_parties_collision_id_party_number ON parties (collision_id, party_number);

CREATE INDEX index_vehicles_collision_id ON vehicles (collision_id);

CREATE INDEX index_injured_witness_passengers_collision_id_party_number ON injured_witness_passengers (collision_id, party_number);

CREATE INDEX index_crash_special_conditions_special_condition ON crash_special_conditions (special_condition);

CREATE INDEX index_party_special_information_special_information ON party_special_information (special_information);

CREATE INDEX index_party_other_associate_factors_other_associate_factor ON party_other_associate_factors (other_associate_factor);
