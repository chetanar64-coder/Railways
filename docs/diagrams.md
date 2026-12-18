# BCS501 Architecture & Design Diagrams (Mermaid.js)

Import any diagram directly in Draw.io via **Arrange -> Insert -> Advanced -> Mermaid**.

---

## 1. Class Diagram

```mermaid
classDiagram
    class users {
        +INTEGER user_id PK
        +TEXT name
        +TEXT email UK
        +TEXT password
        +TEXT role
        +register(name, email, password, role)
        +login(email, password)
        -_require_admin(conn)
    }

    class routes {
        +INTEGER route_id PK
        +TEXT transport_type
        +TEXT source
        +TEXT destination
        +TEXT departure_time
        +REAL fare
        +add_route(transport_type, source, destination, departure_time, fare)
        +get_routes(source, destination, transport_type)
    }

    class seats {
        +INTEGER seat_id PK
        +INTEGER route_id FK
        +TEXT seat_number
        +INTEGER is_booked
        +create_seats_for_route(route_id)
        +get_route_seats(route_id)
    }

    class bookings {
        +INTEGER booking_id PK
        +TEXT pnr_number UK
        +INTEGER user_id FK
        +INTEGER route_id FK
        +TEXT seat_number
        +TEXT status
        +book_seat(user_id, route_id, seat_number)
        +cancel_booking(pnr_number)
        +get_booking_by_pnr(pnr_number)
        +get_all_bookings()
    }

    users "1" --> "0..*" bookings : places
    routes "1" *-- "20" seats : generates
    routes "1" --> "0..*" bookings : scheduled_for
    seats "1" --> "0..*" bookings : assigned_to
```

---

## 2. Sequence Diagram (Double-Booking Prevention Flow)

```mermaid
sequenceDiagram
    autonumber
    actor Passenger
    participant Frontend as Frontend UI
    participant API as Flask API
    participant DB as SQLite DB

    Passenger->>Frontend: Select available seat and click Confirm Booking
    Frontend->>API: POST /api/book (user_id, route_id, seat_number)
    API->>DB: BEGIN EXCLUSIVE
    API->>DB: SELECT is_booked FROM seats WHERE route_id=? AND seat_number=?
    DB-->>API: Return is_booked status

    alt is_booked == 0 (Seat Available)
        API->>DB: UPDATE seats SET is_booked = 1
        API->>API: Generate unique 8-char alphanumeric PNR
        API->>DB: INSERT INTO bookings (pnr_number, user_id, route_id, seat_number, Confirmed)
        API->>DB: COMMIT
        DB-->>API: Commit acknowledged and lock released
        API-->>Frontend: 201 Created (PNR)
        Frontend-->>Passenger: Redirect to ticket.html with PNR boarding pass
    else is_booked == 1 (Seat Already Booked)
        API->>DB: ROLLBACK
        DB-->>API: Transaction rolled back and lock released
        API-->>Frontend: 409 Conflict ("Seat already booked")
        Frontend->>API: GET /api/routes/route_id/seats (Reload seats)
        API-->>Frontend: Updated 20-seat availability grid
        Frontend-->>Passenger: Refresh booked seat to red then display conflict alert
    end
```

---

## 3. Use Case Diagram

```mermaid
flowchart LR
    P["Passenger"]
    A["Admin"]

    subgraph SYS["Railways and Bus Booking System"]
        UC1(["Register / Login"])
        UC2(["Search Routes"])
        UC3(["Select Seat S1-S20"])
        UC4(["Book Ticket"])
        UC5(["View / Cancel PNR"])
        UC6(["Admin Login"])
        UC7(["Add Train / Bus Route"])
        UC8(["View All Bookings"])
    end

    P --- UC1
    P --- UC2
    P --- UC3
    P --- UC4
    P --- UC5

    A --- UC6
    A --- UC7
    A --- UC8

    classDef actor fill:#e0e7ff,stroke:#1d4ed8,stroke-width:2px,color:#0f172a,font-weight:bold;
    classDef usecase fill:#ffffff,stroke:#334155,stroke-width:1.5px,color:#0f172a;

    class P,A actor;
    class UC1,UC2,UC3,UC4,UC5,UC6,UC7,UC8 usecase;
```

---

## 4. Level-1 Data Flow Diagram (DFD)

```mermaid
flowchart TD
    E1["Passenger"]
    E2["Admin"]

    P1("1.0 Auth & Admin Role Verification (X-User-Id / 403)")
    P2("2.0 Route and Seat Management")
    P3("3.0 Booking and Locking Engine")
    P4("4.0 Cancellation Processor")

    D1[("D1: users")]
    D2[("D2: routes")]
    D3[("D3: seats")]
    D4[("D4: bookings")]

    E1 -->|"Registration / Login credentials"| P1
    E2 -->|"Admin login & X-User-Id header"| P1
    P1 -->|"Save or verify hashed password & Admin role"| D1
    D1 -->|"Account record and role"| P1
    P1 -->|"Session user_id, name, role"| E1
    P1 -->|"Session user_id, name, role or 403 Forbidden"| E2
    P1 -->|"Verified Admin access"| P2

    E2 -->|"New Train or Bus route data"| P2
    P2 -->|"Insert route"| D2
    P2 -->|"Auto-generate seats S1-S20"| D3
    E1 -->|"Source, destination, type filters"| P2
    D2 -->|"Matching routes"| P2
    D3 -->|"Seat is_booked statuses"| P2
    P2 -->|"Routes list and seat map"| E1

    E1 -->|"Book request (user_id, route_id, seat_number)"| P3
    P3 -->|"BEGIN EXCLUSIVE check and set is_booked = 1"| D3
    D3 -->|"Current lock status"| P3
    P3 -->|"Insert Confirmed booking with PNR"| D4
    P3 -->|"201 Created (PNR) or 409 Conflict"| E1
    E2 -->|"Request system bookings (X-User-Id)"| P3
    P1 -->|"Verified Admin access"| P3
    D4 -->|"Joined bookings records"| P3
    P3 -->|"All bookings table"| E2

    E1 -->|"PNR lookup or cancel request"| P4
    P4 -->|"Fetch or update status to Cancelled"| D4
    D4 -->|"Booking and route details"| P4
    P4 -->|"Reset seat is_booked = 0"| D3
    P4 -->|"Ticket details or cancellation status"| E1

    classDef entity fill:#e0e7ff,stroke:#1d4ed8,stroke-width:2px,color:#0f172a,font-weight:bold;
    classDef process fill:#dcfce7,stroke:#15803d,stroke-width:2px,color:#0f172a,font-weight:bold;
    classDef store fill:#fef9c3,stroke:#a16207,stroke-width:1.5px,color:#0f172a;

    class E1,E2 entity;
    class P1,P2,P3,P4 process;
    class D1,D2,D3,D4 store;
```
