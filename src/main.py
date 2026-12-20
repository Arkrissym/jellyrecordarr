from flask import Flask, request, make_response
from apscheduler.schedulers.background import BackgroundScheduler
import atexit
import datetime
import os
from jellyfin import Jellyfin
from tmdb import Tmdb
from db import RequestsDB

app = Flask(__name__)

jellyfin = Jellyfin(os.getenv("JELLYFIN_HOST"), os.getenv("JELLYFIN_API_KEY"))
tmdb = Tmdb(os.getenv("TMDB_API_KEY"), os.getenv("TMDB_LANGUAGE"), os.getenv("TMDB_COUNTRY"))
db = RequestsDB()

max_concurrent_recordings = int(os.getenv("MAX_CONCURRENT_RECORDINGS", 1))
unlimited_channels = os.getenv("UNLIMITED_CHANNELS", "").split(";")


@app.route("/api/v3/system/status")
def get_status():
    return {}

@app.route("/api/v3/qualityProfile")
def get_quality_profiles():
    return [{
        "id": 1234,
        "name": "Default"
    }]

@app.route("/api/v3/rootfolder")
def get_root_folder():
    return [{
        "id": "1234",
        "path": "/default"
    }]

@app.route("/api/v3/tag")
def get_tags():
    return []

@app.route("/api/v3/command", methods=["POST"])
def run_command():
    # accept any command, do nothing, return success
    print(f"received command: {request.json}")
    return make_response('', 200)

@app.route("/api/v3/queue")
def get_queue():
    # return requests as 'queued', local media as 'completed'
    movie_requests = [{"id": request["tmdbId"], "movieId": request["tmdbId"], "title": request["title"], "status": "queued"} for request in db.get_movie_requests()]
    movie_requests += [{"id": movie["tmdbId"], "movieId": movie["tmdbId"], "title": movie["title"], "status": movie["status"]} for movie in jellyfin.get_local_movies()]
    return {
        "page": 0,
        "pageSize": len(movie_requests),
        "totalRecords": len(movie_requests),
        "records": movie_requests
    }

@app.route("/api/v3/movie", methods=["GET", "PUT", "POST"])
def movies():
    if request.method == "GET":
        # local files + scheduled recordings + epg + requested movies
        return jellyfin.get_movies() + db.get_movie_requests()
    else:
        print(f"POST/PUT movie: {request.json}")
        # add request to db or update existing request by tmdbId
        return db.upsert_movie_request(request.json)

@app.route("/api/v3/movie/lookup")
def get_movie_lookup():
    term = request.args.get('term')
    if term.startswith("tmdb:"):
        # check existing requests
        movie_request = db.get_movie_request_by_tmdbid(term[5:])
        if movie_request is not None:
            return movie_request
        # fetch tmdb data if id has been requested
        tmdb_movie = tmdb.get_by_id(term[5:])
        titles = [tmdb_movie["title"], tmdb_movie["originalTitle"]]
    
        # check local files for requested title
        for movie in jellyfin.get_local_movies():
            if tmdb_movie["tmdbId"] == movie["tmdbId"]:
                print(f"Found movie: {movie}")
                movie["tags"] = []
                movie["id"] = term[5:]
                movie["tmdbId"] = term[5:]
                return [movie]

        # return tmdb data, clients can then send a request
        tmdb_movie["hasFile"] = False
        tmdb_movie["monitored"] = False
        tmdb_movie["tags"] = []
        return [tmdb_movie]

    # nothing found
    return make_response('[]', 404)

@app.route("/api/v3/movie/<id>", methods=["DELETE"])
def delete_movie(id):
    # delete request by id
    db.delete_request(id)
    print(f"Deleted request for tmdb id {id}")
    return make_response('', 200)


def replace_chars(in_str: str):
    return (in_str.lower()
                .replace(" ", "")
                .replace(".", "")
                .replace(",", "")
                .replace(":", "")
                .replace(";", "")
                .replace("?", "")
                .replace("!", "")
                .replace("+", "")
                .replace("-", ""))

def replace_chars_list(in_list: list(str)):
    return [replace_chars(in_str) for in_str in in_list]

# check scheduled recordings, schedule recordings for requested media if found in epg data
def check_scheduled_recordings():
    requests = db.get_movie_requests()
    if not requests:
        print("No requests")
        return

    local_media = [int(movie["tmdbId"]) for movie in jellyfin.get_local_movies()]
    scheduled_movies = jellyfin.get_scheduled_movies()
    scheduled_movie_titles = [replace_chars(movie["title"]) for movie in scheduled_movies]
    epg_data = jellyfin.get_movies_from_epg()

    for request in requests:
        movie_year = None
        studio = None
        request_titles = [request["title"], request["originalTitle"]]

        try: # load current metadata
            d = tmdb.get_by_id(request["tmdbId"])
            request_titles = [d["title"], d["originalTitle"]]
            movie_year = int(d["year"])
            studio = d["studio"]
        except Exception as e:
            print(f"Error while fetching current metadata: {e}")
        print(f"movie year: {movie_year}")

        try: # load all alternative titles for the requested movie
            for t in tmdb.get_titles_by_id(request["tmdbId"]):
                if not t in request_titles:
                    request_titles.append(t)
        except ValueError as e:
            print(f"Error while fetching alternate titles: {e}")

        if studio is not None:
            additional_titles = []
            for title in request_titles:
                t = studio + title
                if not t in request_titles:
                    additional_titles.append(t)
            request_titles = request_titles + additional_titles

        request_titles = replace_chars_list(request_titles)
        print(request_titles)

        if int(request["tmdbId"]) in local_media:
            print(f"Local media found for {request["title"]}. Deleting request.")
            db.delete_request(request["tmdbId"])
        elif len(list(filter(lambda x: x in scheduled_movie_titles, request_titles))) > 0:
            print(f"Found existing scheduled recording for '{request["title"]}'")
        else:
            scheduled = False
            for epg_movie in epg_data:
                # movie is already scheduled, nothing to do
                if scheduled:
                    break
                # check all known titles and the year
                if replace_chars(epg_movie["title"]) in request_titles and (epg_movie["year"] is None or (int(epg_movie["year"]) >= movie_year-1 and int(epg_movie["year"]) <= movie_year+1)):
                    schedule_conflicts = 0
                    channel_name = jellyfin.get_channel_name(epg_movie["ChannelId"])
                    if channel_name not in unlimited_channels:
                        start = datetime.datetime.fromisoformat(epg_movie["StartDate"])
                        end = datetime.datetime.fromisoformat(epg_movie["EndDate"])
                        # check all scheduled recordings to prevent too many concurrent recordings
                        for scheduled_movie in scheduled_movies:
                            schedule_start = datetime.datetime.fromisoformat(scheduled_movie["StartDate"])
                            schedule_end = datetime.datetime.fromisoformat(scheduled_movie["EndDate"])
                            if (start >= schedule_start and start <= schedule_end) or (end >= schedule_start and end <= schedule_end) or (start <= schedule_start and end >= schedule_end):
                                print(f"'{request["title"]}' at {start} is conflicting with recording of '{scheduled_movie["title"]}' at {schedule_start}")
                                schedule_conflicts += 1
                    if schedule_conflicts < max_concurrent_recordings:
                        print(f"Scheduling recording for '{request["title"]}' ('{epg_movie["title"]}') at {datetime.datetime.fromisoformat(epg_movie["StartDate"])}")
                        jellyfin.schedule_movie_recording(epg_movie["id"])
                        scheduled_movies.append(epg_movie)
                        scheduled_movie_titles.append(replace_chars(epg_movie["title"]))
                        scheduled = True
            if not scheduled:
                print(f"'{request["title"]}' not scheduled. No match found in epg or too many recordings already scheduled.")


scheduler = BackgroundScheduler()
scheduler.add_job(func=check_scheduled_recordings, trigger="interval", seconds=300)
scheduler.start()

# Shut down the scheduler when exiting the app
atexit.register(lambda: scheduler.shutdown())


if __name__ == "__main__":
    app.run("0.0.0.0")
