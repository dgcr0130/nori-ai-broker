from uuid import uuid4

from nori_ai_broker.authorization import Scope
from nori_ai_broker.jobs import Outcome

from test_host_protocol1 import (
    TOOL, activate, current_headers, register, run_host, run_query, submit,
)


def test_current_actor_and_stored_result_are_rechecked_after_delegation_expiry(
    launch, registration_files, receiver, signers, database,
):
    signer, other = signers
    with run_host() as host:
        registration = register(registration_files, {signer.system: (host.url, host.token, "a:string,b:string", 8)})
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate(registration, receiver))
            job = submit(api, signer, "reader")
            result = run_query(api, job).result(6)
            scopes = [scope.stored() for scope in result.dependencies]
            assert len(scopes) == 2
            store = api.app.state.jobs
            args = {"worker_id": job["worker_id"], "ownership": job["ownership"]}
            outcome = Outcome("SUCCEEDED", "SUCCESS", payload={"items": list(result.items)},
                              source_dependencies={"hostScopes": scopes})
            host.denied_fields.add(("row:1", "a"))
            assert not api.run(store.commit_outcome(job["id"], job["attempt"], outcome, **args))
            host.denied_fields.clear()
            assert api.run(store.commit_outcome(job["id"], job["attempt"], outcome, **args))
            database.admin.execute("UPDATE broker.job SET delegation = %s WHERE id = %s", ("now-expired-marker", job["id"]))
            path = f"/v1/analyses/{job['id']}"
            assert api.client.get(path, headers=current_headers(other, "reader")).status_code == 404
            assert api.client.get(path, headers=current_headers(signer, "other")).status_code == 404
            valid = api.client.get(path, headers=current_headers(signer, "reader")).json()
            assert valid["result"]["payload"]["items"][0]["values"] == {"a": "first", "b": "second"}

            host.denied_fields.add(("row:1", "b"))
            denied = api.client.get(path, headers=current_headers(signer, "reader")).json()
            assert denied.keys() == {"jobId", "jobStatus", "createdAt", "terminalAt", "resultAccess"}
            assert denied["resultAccess"] == "DENIED"
            host.denied_fields.clear()
            assert api.client.get(path, headers=current_headers(signer, "reader", ["EQP_READ"])).json() == denied
            host.error = {"policyRevision": True}
            assert api.client.get(path, headers=current_headers(signer, "reader")).json() == denied
            host.error = {"boundaryId": str(uuid4())}
            assert api.client.get(path, headers=current_headers(signer, "reader")).json() == denied
            host.error = {}
            assert "result" in api.client.get(path, headers=current_headers(signer, "reader")).json()
