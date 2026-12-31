"""Use the dashboard's actual sign-in form in web tests."""

import re


def sign_in(client, username, password, url="/login"):
    form = client.get(url)
    token = re.search(rb'name="csrf" value="([^"]+)"', form.content)[1].decode()
    return client.post(url, data={"username": username, "password": password, "csrf": token})
