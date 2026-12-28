# Outage baseline learning note

I learned that local capture doesn't mean data reached the database. Even
though the simulation generator kept sending readings, those readings
weren't stored while FastAPI or the database was offline.

When we restarted FastAPI while the database stayed online, fresh readings
were stored again. During the database-outage test, a database write error
crashed the MQTT listener inside FastAPI. Bringing the database back online
left that listener stopped, so fresh readings continued to go unstored.
Restarting FastAPI created a new listener, and fresh readings reached the
database again.

One gotcha was that FastAPI still showed as healthy even though its MQTT
listener had crashed.

The experiment is tracked in [issue #18](https://github.com/Adyanth-212/EchoTwin/issues/18).
