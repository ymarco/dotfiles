#!/usr/bin/env bb

;; EDITOR=beet_set_lyrics.clj beet edit --all "title:=$(mpc -f '%title%' | head -1)" "artist:=$(mpc -f '%artist%' | head -1)"

(require '[babashka.process :as p :refer [process check]])

(def filename (first *command-line-args*))

(def clipboard-content
  (->> "wl-paste"
       (process {:out :string})
       (check)
       (:out)
       (str/trim)))

(def lyrics clipboard-content)


(as-> filename it
  (slurp it)
  (yaml/parse-string it)
  (conj it {:lyrics lyrics})
  (yaml/generate-string it)
  (spit filename it))

